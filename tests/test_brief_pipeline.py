"""Morning brief: source gathering, payload and failure handling."""

import asyncio
import json
from datetime import UTC, datetime

import pytest

import channels
import config
import heartbeat
import history
from messages import AssistantMessage, UserMessage
from pipelines import brief
from pipelines.context import Ledger, Outcome, PipelineContext, Trace

# A Friday, 07:30 in Helsinki.
NOW = datetime(2026, 6, 12, 4, 30, tzinfo=UTC)
ALL = {
    "home_location": "Springfield",
    "calendars": [{"name": "Family", "url": "https://cal.example/x"}],
    "entsoe_api_key": "k",
    "school_lunch_url": "https://school.example",
}


@pytest.fixture
def run_brief(cfg_file, write_config, monkeypatch):
    """Run the pipeline with stubbed sources; returns (outcome, asked, sent)."""

    def _run(fields, *, results=None, reply="Good morning."):
        write_config(cfg_file, **fields)
        config.reset_cache()
        results = {"calendar": {"events": []}} | (results or {})

        def stub(name):
            def fetch(*_a, **_k):
                r = results.get(name, {"source": name})
                if isinstance(r, Exception):
                    raise r
                return r

            return fetch

        monkeypatch.setattr(brief, "weather", stub("weather"))
        monkeypatch.setattr(brief, "list_calendar_events", stub("calendar"))
        monkeypatch.setattr(brief, "electricity_prices", stub("electricity"))
        monkeypatch.setattr(brief, "school_lunch", stub("school_lunch"))
        asked, sent = [], []

        async def ask(**kw):
            asked.append(kw)
            return reply

        async def deliver(text):
            sent.append(text)

        ctx = PipelineContext(
            config=config.get_config(),
            now=NOW,
            channel="telegram-1",
            trace=Trace(),
            ledger=Ledger(),
            ask_model=ask,
            deliver=deliver,
        )
        return asyncio.run(brief.run(ctx)), asked, sent

    return _run


def _payload(asked):
    return json.loads(asked[0]["user"])


def test_all_sources_make_one_toolless_model_call(run_brief):
    outcome, asked, sent = run_brief(ALL)
    assert outcome == Outcome.DELIVERED and sent == ["Good morning."]
    assert len(asked) == 1 and asked[0]["tools"] == frozenset()
    data = _payload(asked)
    assert {"weather", "calendar", "electricity", "school_lunch"} <= set(data)
    assert data["day_type"] == "weekday" and "unavailable" not in data


def test_unconfigured_sources_are_left_out(run_brief):
    _, asked, _ = run_brief({"home_location": "Springfield"})
    data = _payload(asked)
    assert "weather" in data
    assert not {"calendar", "electricity", "school_lunch", "unavailable"} & set(data)


@pytest.mark.parametrize(
    ("tool", "source"),
    [
        ("weather", "weather"),
        ("list_calendar_events", "calendar"),
        ("electricity_prices", "electricity"),
        ("school_lunch", "school_lunch"),
    ],
)
def test_source_of_a_disallowed_tool_is_not_fetched(run_brief, tool, source):
    names = {
        "weather": "weather",
        "list_calendar_events": "calendar",
        "electricity_prices": "electricity",
        "school_lunch": "school_lunch",
    }
    allowed = [n for n in names if n != tool]
    _, asked, _ = run_brief(ALL | {"allowed_tools": allowed})
    data = _payload(asked)
    assert set(names.values()) & set(data) == set(names.values()) - {source}
    assert "unavailable" not in data


def test_failed_source_is_reported_and_brief_still_goes_out(run_brief):
    results = {
        "weather": RuntimeError("secret detail"),
        "calendar": {"events": [], "unavailable_calendars": ["Work"]},
    }
    outcome, asked, sent = run_brief(ALL, results=results)
    assert outcome == Outcome.DELIVERED and sent
    assert _payload(asked)["unavailable"] == ["weather", "calendar Work"]
    assert "secret detail" not in asked[0]["user"]


def test_every_source_failing_is_a_failure(run_brief):
    with pytest.raises(RuntimeError, match="every source failed: weather"):
        run_brief(
            {"home_location": "Springfield"}, results={"weather": RuntimeError("x")}
        )


def test_no_sources_and_empty_reply_raise(run_brief):
    with pytest.raises(ValueError, match="no data source"):
        run_brief({})
    with pytest.raises(RuntimeError, match="empty reply"):
        run_brief(ALL, reply="<think>hm</think>")


def test_holiday_birthday_and_own_rules(run_brief):
    events = [
        {
            "summary": "Founders' Day",
            "start": "2026-06-12",
            "end": "2026-06-12",
            "holiday": True,
        }
    ]
    fields = ALL | {
        "family": [
            {"name": "Alice", "birthday": "1980-06-12"},
            {"name": "Bob", "birthday": "1982-06-13"},
        ],
        "brief_instructions": "Skip electricity.",
    }
    _, asked, _ = run_brief(fields, results={"calendar": {"events": events}})
    data = _payload(asked)
    assert (data["day_type"], data["holiday"]) == ("holiday", "Founders' Day")
    assert data["birthdays_today"] == [{"name": "Alice", "turns": 46}]
    assert asked[0]["system"].endswith("Skip electricity.")


def test_delivered_brief_joins_the_chat_history(cfg_file, write_config, monkeypatch):
    """End to end through the heartbeat: a reply to the brief has context."""
    write_config(
        cfg_file,
        home_location="Springfield",
        heartbeat_pipelines=[
            {
                "pipeline": "brief",
                "channel": "telegram--100123",
                "schedule": {
                    "days": ["fri"],
                    "time": "07:30",
                    "timezone": "Europe/Helsinki",
                },
            }
        ],
    )
    config.reset_cache()
    monkeypatch.setattr(brief, "weather", lambda *_a, **_k: {"today": "sunny"})
    sent = []

    class _Channel:
        name = "telegram"

        async def notify(self, scope, text):
            sent.append((scope, text))

        def active_scopes(self):
            return ()

    class _Provider:
        name = model = "fake"

        def chat_once(self, history, tools, system):
            assert tools == []
            return AssistantMessage("Good morning, all.")

    monkeypatch.setitem(channels.CHANNELS, "telegram", _Channel())
    monkeypatch.setattr("chat_loop.get_provider", lambda *_a, **_k: _Provider())
    asyncio.run(heartbeat.run_tick(now=NOW))
    assert sent == [("telegram--100123", "Good morning, all.")]
    stored = history.turns_load("telegram--100123")
    assert isinstance(stored[0], UserMessage)
    assert "sunny" in stored[0].content
    assert isinstance(stored[-1], AssistantMessage)
    assert stored[-1].text == "Good morning, all."
    asyncio.run(heartbeat.run_tick(now=NOW))  # same day: not due again
    assert len(sent) == 1
