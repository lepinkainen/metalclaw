"""What a Telegram text message leads to: a turn, stored background, or nothing.

The first half pins the behaviour of a bot that does not use group listening;
it was written against the code before that feature existed.
"""

import asyncio
from types import SimpleNamespace

import pytest

import config
import history
from frontends import common
from frontends import telegram as tg

ALICE, BOB, STRANGER = 5, 6, 666
BOT = SimpleNamespace(id=999, username="butler_bot")
GROUP = -100123


@pytest.fixture
def turns(monkeypatch):
    """Texts that started a model turn, as ``(chat_id, text)``."""
    seen: list[tuple[int, str]] = []

    async def fake_turn(**kw):
        seen.append((common.parse_telegram_scope(kw["scope"]), kw["text"]))

    monkeypatch.setattr(common, "run_text_turn", fake_turn)
    monkeypatch.setattr(tg, "_tool_status_for", lambda *_: None)
    monkeypatch.setattr(tg, "_known_chats", set())
    monkeypatch.setattr(tg, "_telegram_chat_locks", {})
    return seen


@pytest.fixture
def settings(cfg_file, write_config):
    def _apply(**fields):
        fields = {"message_debounce_seconds": 0, "telegram_allowed_users": [ALICE]} | (
            fields
        )
        write_config(cfg_file, **fields)
        config.reset_cache()

    return _apply


def _user(uid):
    name = {ALICE: "Alice", BOB: "Bob"}.get(uid, "Someone")
    return SimpleNamespace(id=uid, username=name.lower(), first_name=name, is_bot=False)


def _update(text, *, uid=ALICE, chat=77, kind="private", reply_to=None):
    entities = {}
    for word in text.split():
        if word.startswith("@"):
            entities[SimpleNamespace(type="mention", user=None)] = word.rstrip(",:?!.")
    message = SimpleNamespace(
        text=text,
        reply_to_message=reply_to,
        parse_entities=lambda types=None: entities,
    )
    return SimpleNamespace(
        message=message,
        effective_chat=SimpleNamespace(id=chat, type=kind, title=None),
        effective_user=_user(uid),
    )


def _send(*updates, wait=0.0):
    async def run():
        ctx = SimpleNamespace(bot=BOT, args=[])
        for u in updates:
            await tg._telegram_handle_message(u, ctx)
        await asyncio.sleep(wait)

    asyncio.run(run())


def _stored(chat=GROUP):
    return [m.content for m in history.turns_load(f"telegram-{chat}")]


# --- without telegram_groups: unchanged behaviour ---


def test_private_message_runs_a_turn_with_the_plain_text(settings, turns):
    settings()
    _send(_update("hello there"))
    assert turns == [(77, "hello there")]
    assert _stored(77) == []  # the turn itself does the storing


def test_private_messages_are_debounced_into_one_turn(settings, turns):
    settings(message_debounce_seconds=0.02)
    _send(_update("look at"), _update("https://shop.example"), wait=0.1)
    assert turns == [(77, "look at\nhttps://shop.example")]


def test_group_without_listening_answers_allowed_sender_untagged(settings, turns):
    settings()
    _send(_update("hello", chat=GROUP, kind="supergroup"))
    _send(_update("hi", uid=STRANGER, chat=GROUP, kind="supergroup"))
    assert turns == [(GROUP, "hello")]
    assert _stored() == []


def test_group_without_listening_debounces_by_chat(settings, turns):
    settings(message_debounce_seconds=0.02, telegram_allowed_users=[ALICE, BOB])
    _send(
        _update("one", chat=GROUP, kind="group"),
        _update("two", uid=BOB, chat=GROUP, kind="group"),
        wait=0.1,
    )
    assert turns == [(GROUP, "one\ntwo")]
