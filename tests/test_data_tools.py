"""Calendar, electricity and school lunch tools, plus the longer forecast."""

import importlib
import time
from datetime import UTC, date, datetime
from typing import Any

import httpx
import icalendar
import pytest

import config
import registry
import tools  # noqa: F401 registers the tools
from tests.test_weather_trains import _entry, _FakeHTTP
from tools import _http

calendars = importlib.import_module("tools.calendars")
electricity = importlib.import_module("tools.electricity")
school_lunch = importlib.import_module("tools.school_lunch")
weather = importlib.import_module("tools.weather")

SECRET = "s3cret-token"


@pytest.fixture(autouse=True)
def helsinki(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Helsinki")
    time.tzset()
    calendars._cache.clear()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def settings(cfg_file, write_config):
    def _apply(**fields):
        write_config(cfg_file, **fields)
        config.reset_cache()

    return _apply


def _serve(monkeypatch, responses: dict[str, httpx.Response | Exception]) -> list[str]:
    """Answer the shared HTTP client from ``responses`` (URL substring -> reply)."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        for part, reply in responses.items():
            if part in url:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        raise AssertionError(f"unexpected URL {url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(_http, "HTTP", client)
    monkeypatch.setattr(school_lunch, "HTTP", client)
    return seen


def _freeze(monkeypatch, module, now_utc: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_utc.astimezone(tz) if tz else now_utc.replace(tzinfo=None)

    # Naive now() must be local time for astimezone() to be right.
    local = now_utc.astimezone().replace(tzinfo=None)
    monkeypatch.setattr(
        _Frozen,
        "now",
        classmethod(lambda cls, tz=None: now_utc.astimezone(tz) if tz else local),
    )
    monkeypatch.setattr(module, "datetime", _Frozen)


def _ics(*events: str) -> bytes:
    body = "\r\n".join(
        "BEGIN:VEVENT\r\n" + "\r\n".join(e.strip().split("\n")) + "\r\nEND:VEVENT"
        for e in events
    )
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        + body
        + "\r\nEND:VCALENDAR\r\n"
    ).encode()


def _summaries(result: dict[str, Any]) -> list[str]:
    return [e["summary"] for e in result["events"]]


# --- offered only when configured ---


@pytest.mark.parametrize(
    ("tool", "fields"),
    [
        ("list_calendar_events", {"calendars": [{"name": "A", "url": "https://x"}]}),
        ("electricity_prices", {"entsoe_api_key": SECRET}),
        ("school_lunch", {"school_lunch_url": "https://school.example"}),
    ],
)
def test_tool_is_offered_only_when_configured(settings, tool, fields):
    settings()
    assert tool not in registry.available_tools()
    settings(**fields)
    assert tool in registry.available_tools()


# --- calendar ---

FEED = {"name": "Family", "url": f"webcal://cal.example/{SECRET}/family.ics"}


def test_recurring_event_keeps_local_time_across_dst(settings, monkeypatch):
    settings(calendars=[FEED])
    feed = _ics(
        "UID:1\nSUMMARY:Practice\n"
        "DTSTART;TZID=Europe/Helsinki:20260301T180000\n"
        "DTEND;TZID=Europe/Helsinki:20260301T190000\nRRULE:FREQ=WEEKLY"
    )
    seen = _serve(monkeypatch, {"cal.example": httpx.Response(200, content=feed)})
    # Finland moves to summer time on 29 March 2026.
    out = calendars.list_calendar_events(date(2026, 3, 22), days=8)
    assert [e["start"] for e in out["events"]] == [
        "2026-03-22T18:00+02:00",
        "2026-03-29T18:00+03:00",
    ]
    assert seen[0].startswith("https://")


def test_moved_and_cancelled_occurrences(settings, monkeypatch):
    settings(calendars=[FEED])
    feed = _ics(
        "UID:1\nSUMMARY:Class\nDTSTART:20260601T060000Z\nDTEND:20260601T070000Z\n"
        "RRULE:FREQ=DAILY;COUNT=4\nEXDATE:20260602T060000Z",
        "UID:1\nRECURRENCE-ID:20260603T060000Z\nSUMMARY:Class moved\n"
        "DTSTART:20260603T100000Z\nDTEND:20260603T110000Z",
        "UID:2\nSUMMARY:Off\nSTATUS:CANCELLED\n"
        "DTSTART:20260601T080000Z\nDTEND:20260601T090000Z",
    )
    _serve(monkeypatch, {"cal.example": httpx.Response(200, content=feed)})
    out = calendars.list_calendar_events(date(2026, 6, 1), days=7)
    assert _summaries(out) == ["Class", "Class moved", "Class"]
    assert out["events"][1]["start"] == "2026-06-03T13:00+03:00"


def test_all_day_events_use_inclusive_end_and_do_not_leak(settings, monkeypatch):
    settings(calendars=[FEED | {"holiday": True}])
    feed = _ics(
        "UID:1\nSUMMARY:Trip\nDTSTART;VALUE=DATE:20260610\nDTEND;VALUE=DATE:20260613",
        "UID:2\nSUMMARY:Yesterday\nDTSTART;VALUE=DATE:20260611\n"
        "DTEND;VALUE=DATE:20260612",
        "UID:3\nSUMMARY:No end\nDTSTART;VALUE=DATE:20260612",
        "UID:4\nSUMMARY:Tomorrow\nDTSTART;VALUE=DATE:20260613",
    )
    _serve(monkeypatch, {"cal.example": httpx.Response(200, content=feed)})
    out = calendars.list_calendar_events(date(2026, 6, 12))
    assert _summaries(out) == ["Trip", "No end"]
    assert (out["events"][0]["start"], out["events"][0]["end"]) == (
        "2026-06-10",
        "2026-06-12",
    )
    assert out["events"][0]["holiday"] is True


def test_event_near_midnight_lands_on_the_local_day(settings, monkeypatch):
    settings(calendars=[FEED])
    feed = _ics("UID:1\nSUMMARY:Late\nDTSTART:20260611T213000Z\nDTEND:20260611T220000Z")
    _serve(monkeypatch, {"cal.example": httpx.Response(200, content=feed)})
    assert _summaries(calendars.list_calendar_events(date(2026, 6, 11))) == []
    assert _summaries(calendars.list_calendar_events(date(2026, 6, 12))) == ["Late"]


def test_filters_and_cache(settings, monkeypatch):
    other = {"name": "Work", "url": "https://work.example/w.ics"}
    settings(calendars=[FEED, other])
    a = _ics("UID:1\nSUMMARY:Dentist\nLOCATION:Main St\nDTSTART:20260612T060000Z")
    b = _ics("UID:2\nSUMMARY:Standup\nDTSTART:20260612T050000Z")
    seen = _serve(
        monkeypatch,
        {
            "cal.example": httpx.Response(200, content=a),
            "work.example": httpx.Response(200, content=b),
        },
    )
    day = date(2026, 6, 12)
    assert _summaries(calendars.list_calendar_events(day)) == ["Standup", "Dentist"]
    assert _summaries(calendars.list_calendar_events(day, query="main")) == ["Dentist"]
    assert _summaries(calendars.list_calendar_events(day, calendar="wo")) == ["Standup"]
    assert len(seen) == 2  # one fetch per feed
    with pytest.raises(ValueError, match="Calendars: Family, Work"):
        calendars.list_calendar_events(day, calendar="nope")


def test_one_broken_feed_does_not_hide_the_other(settings, monkeypatch, caplog):
    settings(
        calendars=[FEED, {"name": "Work", "url": "https://work.example/w.ics"}],
    )
    b = _ics("UID:2\nSUMMARY:Standup\nDTSTART:20260612T050000Z")
    _serve(
        monkeypatch,
        {
            "cal.example": httpx.Response(403),
            "work.example": httpx.Response(200, content=b),
        },
    )
    out = calendars.list_calendar_events(date(2026, 6, 12))
    assert _summaries(out) == ["Standup"]
    assert out["unavailable_calendars"] == ["Family"]
    assert SECRET not in caplog.text and "HTTP 403" in caplog.text


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500),
        httpx.ConnectError(f"cannot reach https://cal.example/{SECRET}"),
        httpx.Response(200, content=b"<html>login</html>"),
    ],
)
def test_calendar_errors_never_contain_the_feed_url(settings, monkeypatch, reply):
    settings(calendars=[FEED])
    _serve(monkeypatch, {"cal.example": reply})
    with pytest.raises(RuntimeError) as e:
        calendars.list_calendar_events(date(2026, 6, 12))
    assert SECRET not in str(e.value) and "Family" in str(e.value)


# --- electricity ---


def _prices_xml(resolution: str, points: dict[int, float], hours: int = 24) -> bytes:
    pts = "".join(
        f"<Point><position>{i}</position><price.amount>{p}</price.amount></Point>"
        for i, p in points.items()
    )
    end = datetime(2026, 6, 11, 21, tzinfo=UTC).timestamp() + hours * 3600
    end_text = datetime.fromtimestamp(end, UTC).strftime("%Y-%m-%dT%H:%MZ")
    return (
        '<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3">'
        "<TimeSeries><Period><timeInterval><start>2026-06-11T21:00Z</start>"
        f"<end>{end_text}</end></timeInterval><resolution>{resolution}</resolution>"
        f"{pts}</Period></TimeSeries></Publication_MarketDocument>"
    ).encode()


def test_hourly_prices_fill_repeated_points(settings, monkeypatch):
    settings(entsoe_api_key=SECRET)
    _freeze(monkeypatch, electricity, datetime(2026, 6, 12, 5, 0, tzinfo=UTC))
    # Hours 2-10 repeat the first price and are left out of the document.
    xml = _prices_xml("PT60M", {1: 50.0, 11: 10.0, 14: 200.0})
    seen = _serve(monkeypatch, {"entsoe": httpx.Response(200, content=xml)})
    out = electricity.electricity_prices()
    assert out["date"] == "2026-06-12"
    assert len(out["hours"]) == 24
    assert out["hours"][5] == {"hour": "05:00", "price": 5.0}
    assert out["cheapest_hour"] == {"hour": "10:00", "price": 1.0}
    assert out["most_expensive_hour"] == {"hour": "13:00", "price": 20.0}
    assert out["cheapest_3h_window"] == {
        "start": "10:00",
        "end": "13:00",
        "average": 1.0,
    }
    assert "periodStart=202606112100" in seen[0]


def test_quarter_hour_prices_are_averaged_per_hour(settings, monkeypatch):
    settings(entsoe_api_key=SECRET)
    _freeze(monkeypatch, electricity, datetime(2026, 6, 12, 5, 0, tzinfo=UTC))
    xml = _prices_xml("PT15M", {1: 10.0, 2: 20.0, 3: 30.0, 4: 40.0}, hours=1)
    _serve(monkeypatch, {"entsoe": httpx.Response(200, content=xml)})
    out = electricity.electricity_prices()
    assert out["hours"] == [{"hour": "00:00", "price": 2.5}]
    assert out["cheapest_3h_window"] is None


def test_unpublished_prices_and_key_not_leaked(settings, monkeypatch):
    settings(entsoe_api_key=SECRET)
    _freeze(monkeypatch, electricity, datetime(2026, 6, 12, 5, 0, tzinfo=UTC))
    ack = b"<Acknowledgement_MarketDocument><Reason/></Acknowledgement_MarketDocument>"
    _serve(monkeypatch, {"entsoe": httpx.Response(200, content=ack)})
    assert electricity.electricity_prices("tomorrow")["available"] is False
    _serve(monkeypatch, {"entsoe": httpx.Response(401)})
    with pytest.raises(RuntimeError) as e:
        electricity.electricity_prices()
    assert SECRET not in str(e.value) and "401" in str(e.value)


# --- school lunch ---

_MENU = """
<div class="menu-content">
 <div class="aromi-this-week aromi-menu-language-fi">
  <div class="aromi-menu-day"><h2 class="aromi-menu-day-name">Maanantai 1.12.2025</h2>
   <div class="aromi-menu-day-meal">
    <span class="aromi-menu-meal-category">Lounas</span>
    <strong class="aromi-menu-day-meal-name">Kalakeitto</strong>
    <strong class="diet-character">L</strong><strong class="diet-character">L</strong>
    <span class="aromi-menu-day-meal-name">Ruisleipä</span>
   </div>
   <div class="aromi-menu-day-meal">
    <span class="aromi-menu-meal-category">Kasvislounas</span>
    <strong class="aromi-menu-day-meal-name">Kasvispata</strong>
   </div>
  </div>
 </div>
 <div class="aromi-this-week aromi-menu-language-en">
  <div class="aromi-menu-day"><h2 class="aromi-menu-day-name">Monday 2.12.2025</h2></div>
 </div>
</div>"""


def test_school_lunch_day_and_missing_day(settings, monkeypatch):
    settings(school_lunch_url="https://school.example/menu", school_lunch_name="Oak")
    _serve(monkeypatch, {"school.example": httpx.Response(200, text=_MENU)})
    out = school_lunch.school_lunch(date(2025, 12, 1))
    assert out["available"] is True and out["school"] == "Oak"
    assert out["lunch"] == {
        "name": "Kalakeitto",
        "sides": ["Ruisleipä"],
        "diets": ["L"],
    }
    assert out["vegetarian"]["name"] == "Kasvispata"
    missing = school_lunch.school_lunch(date(2025, 12, 2))
    assert missing["available"] is False
    assert missing["listed_days"] == ["2025-12-01"]


# --- weather: longer forecast ---


def test_weather_default_output_has_no_new_fields(monkeypatch):
    _freeze(monkeypatch, weather, datetime(2026, 6, 12, 5, 0, tzinfo=UTC))
    http = _FakeHTTP(
        {
            "nominatim": [{"lat": "1", "lon": "2", "display_name": "Springfield"}],
            "met.no": {
                "properties": {"timeseries": [_entry("2026-06-12T06:00:00Z", 10.0)]}
            },
        }
    )
    monkeypatch.setattr(weather, "HTTP", http)
    out = weather.weather("Springfield")
    assert set(out) == {"source", "location", "current", "today", "tomorrow"}
    assert http.calls[1][0].endswith("/compact")


def test_weather_days_and_hourly(monkeypatch):
    _freeze(monkeypatch, weather, datetime(2026, 6, 12, 5, 0, tzinfo=UTC))
    series = [
        _entry("2026-06-12T06:00:00Z", 10.0),
        _entry("2026-06-12T09:00:00Z", 18.0),
        _entry("2026-06-13T09:00:00Z", 20.0),
        _entry("2026-06-14T09:00:00Z", 21.0),
    ]
    series[1]["data"]["instant"]["details"] |= {
        "ultraviolet_index_clear_sky": 5.1,
        "wind_speed": 7.0,
    }
    series[1]["data"]["next_1_hours"]["details"] = {"precipitation_amount": 0.4}
    http = _FakeHTTP(
        {
            "nominatim": [{"lat": "1", "lon": "2", "display_name": "Springfield"}],
            "met.no": {"properties": {"timeseries": series}},
        }
    )
    monkeypatch.setattr(weather, "HTTP", http)
    out = weather.weather("Springfield", days=2, hourly=True)
    assert [d["date"] for d in out["daily"]] == ["2026-06-12", "2026-06-13"]
    assert out["daily"][0]["uv_index_max"] == 5.1
    assert out["daily"][0]["wind_max_m_s"] == 7.0
    assert [h["time"] for h in out["hourly_today"]] == ["09:00", "12:00"]
    assert out["hourly_today"][1]["precipitation_mm"] == 0.4
    assert http.calls[1][0].endswith("/complete")


@pytest.mark.parametrize("rule", ["FREQ=SECONDLY", "FREQ=HOURLY;BYMINUTE=1,2"])
def test_events_repeating_too_often_are_skipped(settings, monkeypatch, rule):
    settings(calendars=[FEED])
    feed = _ics(
        f"UID:1\nSUMMARY:Flood\nDTSTART:20260612T050000Z\nRRULE:{rule}",
        "UID:3\nSUMMARY:Endless\nDTSTART:19700101T050000Z\n"
        "DTEND:20700101T050000Z\nRRULE:FREQ=DAILY",
        "UID:2\nSUMMARY:Real\nDTSTART:20260612T060000Z\nRRULE:FREQ=DAILY;BYHOUR=6,9",
    )
    _serve(monkeypatch, {"cal.example": httpx.Response(200, content=feed)})
    out = calendars.list_calendar_events(date(2026, 6, 12), days=2)
    assert _summaries(out) == ["Real"] * 4


def test_oversized_feed_is_refused(settings, monkeypatch):
    settings(calendars=[FEED])
    monkeypatch.setattr(_http, "_MAX_BYTES", 10)
    _serve(monkeypatch, {"cal.example": httpx.Response(200, content=b"x" * 50)})
    with pytest.raises(RuntimeError, match="could not read calendars"):
        calendars.list_calendar_events(date(2026, 6, 12))


@pytest.mark.parametrize(
    "event",
    [
        "DTSTART:20700101T050000Z\nDTEND:19700101T050000Z\nRRULE:FREQ=DAILY",
        (
            "DTSTART:19700101T050000Z\nDTEND:20700101T050000Z\n"
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260612T060000Z"
        ),
        (
            "DTSTART:19700101T050000Z\nDTEND:19700101T060000Z\n"
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260612T060000Z"
        ),
    ],
    ids=["end-before-start", "long-override", "far-moved-override"],
)
def test_disguised_costly_events_are_detected(event):
    feed = icalendar.Calendar.from_ical(_ics(f"UID:1\nSUMMARY:x\n{event}"))
    assert calendars._is_costly(feed.walk("VEVENT")[0])


def test_ordinary_overrides_are_kept():
    feed = icalendar.Calendar.from_ical(
        _ics(
            "UID:1\nSUMMARY:x\nDTSTART:20260613T060000Z\nDTEND:20260613T070000Z\n"
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260612T060000Z",
            "UID:1\nSUMMARY:x\nDTSTART:20260901T060000Z\nRECURRENCE-ID:20260619T060000Z",
        )
    )
    assert not any(calendars._is_costly(e) for e in feed.walk("VEVENT"))
