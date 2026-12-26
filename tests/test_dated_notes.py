"""Notes tied to a day: tools, who sees them, and the morning brief."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest

import chat_loop
import config
import history
import registry
from pipelines import brief
from pipelines.context import Ledger, PipelineContext, Trace
from registry import available_tools
from tools import add_dated_note, dated_notes, list_dated_notes, remove_dated_note

GROUP, PRIVATE = "telegram--100123", "telegram-77"
BRIEF = {"pipeline": "brief", "every": "1d", "channel": GROUP}
NAMES = {"add_dated_note", "list_dated_notes", "remove_dated_note"}
TODAY = date(2026, 6, 10)  # a Wednesday


@pytest.fixture
def settings(cfg_file, write_config, monkeypatch):
    monkeypatch.setattr(dated_notes, "_today", lambda: TODAY)

    def _apply(**fields):
        fields = {
            "heartbeat_pipelines": [BRIEF],
            "telegram_groups": [-100123],
            "home_location": "Springfield",
        } | fields
        write_config(cfg_file, **fields)
        config.reset_cache()

    return _apply


def _in(scope: str | None, call: Callable[[], Any]) -> Any:
    token = chat_loop.current_scope.set(scope)
    try:
        return call()
    finally:
        chat_loop.current_scope.reset(token)


def _add(scope, day, text, end=None):
    return _in(scope, lambda: add_dated_note(day, text, end))


def _texts(scope):
    return [n["text"] for n in _in(scope, list_dated_notes)["notes"]]


def _brief_notes(monkeypatch, channel=GROUP):
    """The ``notes`` the brief of 10 June would give the model."""
    asked = []

    async def ask(**kw):
        asked.append(json.loads(kw["user"]))
        return "Good morning."

    async def deliver(text):
        pass

    monkeypatch.setattr(brief, "weather", lambda *_a, **_k: {"sky": "clear"})
    ctx = PipelineContext(
        config=config.get_config(),
        now=datetime(2026, 6, 10, 9, 0, tzinfo=UTC),
        channel=channel,
        trace=Trace(),
        ledger=Ledger(),
        ask_model=ask,
        deliver=deliver,
    )
    asyncio.run(brief.run(ctx))
    return asked[0]


def test_only_offered_when_a_brief_is_scheduled(settings):
    settings()
    assert set(available_tools()) >= NAMES
    assert "add_dated_note" in chat_loop._base_prompt()
    settings(heartbeat_pipelines=[])
    assert not NAMES & set(available_tools())
    assert "add_dated_note" not in chat_loop._base_prompt()


def test_model_arguments_are_parsed(settings):
    settings()
    args = {"date": "2026-06-11", "text": "School trip"}
    out = _in(GROUP, lambda: chat_loop._run_tool("add_dated_note", args))
    assert isinstance(out, dict) and out["status"] == "saved"
    assert out["note"]["weekday"] == "Thursday" and "warning" not in out
    tool = registry.get_tool("add_dated_note")
    assert tool is not None
    params = tool.schema["function"]["parameters"]
    assert params["required"] == ["date", "text"]


def test_brief_gets_the_notes_of_the_days_it_covers(settings, monkeypatch):
    settings(brief_days_ahead=2)
    _add(GROUP, date(2026, 6, 12), "Friday thing")
    _add(GROUP, date(2026, 6, 13), "too far ahead")
    _add(GROUP, date(2026, 6, 10), "today thing")
    _add(GROUP, date(2026, 6, 8), "camp week", end=date(2026, 6, 10))
    notes = _brief_notes(monkeypatch)["notes"]
    assert [n["text"] for n in notes] == ["camp week", "today thing", "Friday thing"]
    assert notes[0]["end_date"] == "2026-06-10" and "end_date" not in notes[1]


def test_removed_note_leaves_the_brief(settings, monkeypatch):
    settings()
    note_id = _add(GROUP, TODAY, "x")["note"]["id"]
    assert _in(GROUP, lambda: remove_dated_note(note_id))["status"] == "removed"
    assert _in(GROUP, lambda: remove_dated_note(note_id))["status"] == "not_found"
    assert _texts(GROUP) == [] and "notes" not in _brief_notes(monkeypatch)


def test_private_note_stays_out_of_the_group(settings, monkeypatch):
    settings()
    out = _add(PRIVATE, TODAY, "buy the gift")
    assert "NOT appear" in out["warning"]
    _add(GROUP, TODAY, "guests at six")
    assert _texts(GROUP) == ["guests at six"]
    assert _texts(PRIVATE) == ["buy the gift", "guests at six"]
    assert [n["text"] for n in _brief_notes(monkeypatch)["notes"]] == ["guests at six"]
    secret = out["note"]["id"]
    assert _in(GROUP, lambda: remove_dated_note(secret))["status"] == "not_found"


def test_brief_to_a_private_chat_shows_its_notes(settings, monkeypatch):
    settings(heartbeat_pipelines=[BRIEF | {"channel": PRIVATE}])
    assert "warning" not in _add(PRIVATE, TODAY, "mine")
    assert _brief_notes(monkeypatch, PRIVATE)["notes"][0]["text"] == "mine"


def test_bad_dates_and_missing_chat_are_refused(settings):
    settings()
    assert _add(GROUP, date(2026, 6, 9), "x")["error"] == "in_the_past"
    end = date(2026, 6, 11)
    assert _add(GROUP, date(2026, 6, 12), "x", end)["error"] == "invalid_dates"
    assert _add(None, TODAY, "x")["error"] == "no_chat"
    assert _texts(GROUP) == []


def test_brief_goes_out_when_notes_cannot_be_read(settings, monkeypatch):
    settings()

    def broken(*_):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(brief, "notes_between", broken)
    assert _brief_notes(monkeypatch)["unavailable"] == ["notes"]


def test_disallowed_tool_keeps_notes_out_of_the_brief(settings, monkeypatch):
    settings()
    _add(GROUP, TODAY, "x")
    settings(allowed_tools=["weather"])
    assert "notes" not in _brief_notes(monkeypatch)


def test_retention_deletes_only_notes_whose_day_has_passed(settings):
    settings()
    _add(GROUP, date(2026, 6, 11), "soon over")
    _add(GROUP, date(2026, 12, 24), "far ahead")
    assert history.prune_before("2026-06-12T08:00:00+00:00") == 1
    assert _texts(GROUP) == ["far ahead"]
