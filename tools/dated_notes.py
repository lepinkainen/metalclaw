"""Notes tied to a day, shown in the morning brief (``pipelines/brief.py``)."""

import datetime as dt
import logging
from typing import Any

from pydantic import BaseModel, Field

import history
from config import Config, get_config
from registry import tool

log = logging.getLogger(__name__)


def _brief_scheduled(cfg: Config) -> bool:
    return any(p.pipeline == "brief" for p in cfg.heartbeat_pipelines)


def _today() -> dt.date:
    return dt.datetime.now().astimezone().date()


def _scope() -> str | None:
    import chat_loop  # local: chat_loop is not importable at registration time

    return chat_loop.current_scope.get()


def _reaches_a_brief(cfg: Config, scope: str) -> bool:
    for spec in cfg.heartbeat_pipelines:
        if spec.pipeline == "brief":
            visible = cfg.visible_scopes(spec.channel or cfg.heartbeat_default_channel)
            if visible is None or scope in visible:
                return True
    return False


def _as_dict(note: history.DatedNote) -> dict[str, Any]:
    # The weekday lets the model notice that it picked the wrong date.
    out: dict[str, Any] = {
        "id": note.id,
        "date": note.first_day,
        "weekday": dt.date.fromisoformat(note.first_day).strftime("%A"),
        "text": note.text,
    }
    if note.last_day != note.first_day:
        out["end_date"] = note.last_day
    return out


def notes_between(
    first: dt.date, last: dt.date, scope: str | None
) -> list[dict[str, Any]]:
    """Notes touching ``first``..``last`` that may be shown in chat ``scope``."""
    visible = get_config().visible_scopes(scope)
    rows = history.dated_notes(first.isoformat(), last.isoformat(), visible)
    return [_as_dict(n) for n in rows]


class _AddDatedNoteArgs(BaseModel):
    date: dt.date = Field(description="The day the note is about, YYYY-MM-DD.")
    text: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "The note, understandable on its own and without relative words like "
            "'tomorrow', e.g. 'Bob has a school trip and needs a packed lunch'."
        ),
    )
    end_date: dt.date | None = Field(
        default=None, description="Last day, if the note covers several days."
    )


@tool(
    description=(
        "Save a note about a particular day, e.g. a school trip on Thursday. It "
        "appears in the daily brief on that day and the days just before it. Use "
        "create_heartbeat_action instead when someone wants a message at a set time."
    ),
    args=_AddDatedNoteArgs,
    configured=_brief_scheduled,
)
def add_dated_note(
    date: dt.date,
    text: str,
    end_date: dt.date | None = None,
) -> dict[str, Any]:
    scope = _scope()
    if scope is None:
        return {"error": "no_chat", "message": "Notes can only be added from a chat."}
    last = end_date or date
    if last < date:
        return {"error": "invalid_dates", "message": "end_date is before date."}
    if last < _today():
        return {"error": "in_the_past", "message": f"{last} has already passed."}
    note = history.dated_note_add(
        scope, date.isoformat(), last.isoformat(), text.strip()
    )
    log.info("add_dated_note id=%d date=%s scope=%s", note.id, date, scope)
    out: dict[str, Any] = {"status": "saved", "note": _as_dict(note)}
    if not _reaches_a_brief(get_config(), scope):
        out["warning"] = (
            "This chat is private, so the note will NOT appear in the group's "
            "brief. Tell the user to add it in the group if it should."
        )
    return out


@tool(
    description="List the saved dated notes for today and later, with their ids.",
    parallel_safe=True,
    configured=_brief_scheduled,
)
def list_dated_notes() -> dict[str, Any]:
    return {"notes": notes_between(_today(), dt.date.max, _scope())}


class _RemoveDatedNoteArgs(BaseModel):
    note_id: int = Field(description="The note's id, from list_dated_notes.")


@tool(
    description=(
        "Remove a dated note, e.g. because plans changed. To change a note, "
        "remove it and add a new one."
    ),
    args=_RemoveDatedNoteArgs,
    configured=_brief_scheduled,
)
def remove_dated_note(note_id: int) -> dict[str, Any]:
    visible = get_config().visible_scopes(_scope())
    removed = history.dated_note_remove(note_id, visible)
    log.info("remove_dated_note id=%d found=%s", note_id, removed)
    return {"status": "removed" if removed else "not_found", "note_id": note_id}
