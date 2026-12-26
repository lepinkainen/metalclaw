"""What a Telegram text message leads to: a turn, stored background, or nothing.

The first half pins the behaviour of a bot that does not use group listening;
it was written against the code before that feature existed.
"""

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

import chat_loop
import config
import history
from frontends import common
from frontends import telegram as tg
from messages import UserMessage
from tools import (
    cancel_heartbeat_action,
    create_heartbeat_action,
    list_heartbeat_actions,
    search_conversation_history,
)

ALICE, BOB, STRANGER = 5, 6, 666
BOT = SimpleNamespace(id=999, username="butler_bot")
GROUP = -100123


@pytest.fixture
def turns(monkeypatch):
    """Texts that started a model turn, as ``(chat_id, text)``."""
    seen: list[tuple[int | None, str]] = []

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


class _Mention:
    """Hashable stand-in for ``telegram.MessageEntity``."""

    type = "mention"
    user = None


def _user(uid):
    name = {ALICE: "Alice", BOB: "Bob"}.get(uid, "Someone")
    return SimpleNamespace(id=uid, username=name.lower(), first_name=name, is_bot=False)


def _update(text, *, uid=ALICE, chat=77, kind="private", reply_to=None):
    entities = {}
    for word in text.split():
        if word.startswith("@"):
            entities[_Mention()] = word.rstrip(",:?!.")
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
        ctx = Mock(bot=BOT, args=[])
        for u in updates:
            await tg._telegram_handle_message(u, ctx)
        await asyncio.sleep(wait)

    asyncio.run(run())


def _stored(chat=GROUP):
    return _user_texts(f"telegram-{chat}")


def _user_texts(scope):
    messages = history.turns_load(scope)
    texts = [m.content for m in messages if isinstance(m, UserMessage)]
    assert len(texts) == len(messages)  # nothing but user messages is stored
    return texts


def _in_scope(scope: str | None, tool: Callable[[], Any]) -> Any:
    """Call a tool as if the model had called it in that chat."""
    token = chat_loop.current_scope.set(scope)
    try:
        return tool()
    finally:
        chat_loop.current_scope.reset(token)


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


# --- with telegram_groups: read along, answer only when addressed ---


def _group(text, **kw):
    return _update(text, chat=kw.pop("chat", GROUP), kind="supergroup", **kw)


def _from_bot(text="Good morning."):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=BOT.id))


def test_untagged_message_is_stored_and_not_answered(settings, turns, caplog):
    caplog.set_level("DEBUG")
    settings(telegram_groups=[GROUP], family=[{"name": "Mum", "telegram_id": ALICE}])
    _send(_group("dentist moved to Thursday"), _group("ok", uid=BOB))
    assert turns == []
    assert _stored() == ["Mum: dentist moved to Thursday", "Bob: ok"]
    assert "dentist" not in caplog.text


@pytest.mark.parametrize(
    "text", ["@butler_bot what is today?", "what is today? @Butler_Bot"]
)
def test_tagged_message_runs_a_turn_with_the_sender_name(settings, turns, text):
    settings(telegram_groups=[GROUP])
    # Bob is not in telegram_allowed_users; group membership is enough.
    _send(_group(text, uid=BOB))
    assert turns == [(GROUP, "Bob: what is today?")]
    assert _stored() == []


def test_tagging_someone_else_is_background(settings, turns):
    settings(telegram_groups=[GROUP])
    _send(_group("@bob are you home?"), _group("@butler_bot2 hi"))
    assert turns == [] and len(_stored()) == 2


def test_reply_to_the_bot_needs_no_tag_and_carries_the_quote(settings, turns):
    settings(telegram_groups=[GROUP])
    _send(_group("what time?", reply_to=_from_bot("Practice today.")))
    assert turns == [
        (GROUP, "Alice: [replying to you: Practice today.]\nwhat time?"),
    ]


def test_tagged_reply_to_another_person_quotes_them(settings, turns):
    settings(telegram_groups=[GROUP])
    other = SimpleNamespace(text="Party on 5 July", from_user=_user(BOB))
    _send(_group("@butler_bot remember this", reply_to=other))
    _send(_group("nice", reply_to=other))
    assert turns == [
        (GROUP, "Alice: [replying to Bob: Party on 5 July]\nremember this")
    ]
    assert _stored() == ["Alice: nice"]


def test_unlisted_group_is_ignored_even_for_allowed_senders(settings, turns, caplog):
    settings(telegram_groups=[GROUP])
    _send(_group("@butler_bot hi", chat=-42))
    assert turns == [] and _stored(-42) == []
    assert history.known_chats_all("telegram") == []
    assert "unlisted group id=-42" in caplog.text


def test_empty_group_list_ignores_every_group(settings, turns):
    settings(telegram_groups=[])
    _send(_group("@butler_bot hi"))
    assert turns == [] and _stored() == []


def test_private_chat_keeps_the_sender_allowlist(settings, turns):
    settings(telegram_groups=[GROUP])
    _send(_update("hello"), _update("hello", uid=BOB))
    assert turns == [(77, "hello")]


def test_bots_and_edits_are_ignored(settings, turns):
    settings(telegram_groups=[GROUP])
    from_bot = _group("@butler_bot hi")
    from_bot.effective_user.is_bot = True
    edited = _group("@butler_bot hi")
    edited.message = None
    _send(from_bot, edited)
    assert turns == [] and _stored() == []


def test_group_debounce_never_merges_two_people(settings, turns):
    settings(telegram_groups=[GROUP], message_debounce_seconds=0.02)
    _send(
        _group("@butler_bot is it raining"),
        _group("@butler_bot any mail?", uid=BOB),
        _group("tomorrow I mean"),  # Alice is still typing her question
        wait=0.1,
    )
    assert sorted(turns) == [
        (GROUP, "Alice: is it raining\ntomorrow I mean"),
        (GROUP, "Bob: any mail?"),
    ]
    assert _stored() == []


def test_background_waits_for_a_running_turn(settings, turns):
    settings(telegram_groups=[GROUP])

    async def run():
        ctx = Mock(bot=BOT, args=[])
        async with tg._chat_lock(GROUP):
            task = asyncio.create_task(tg._telegram_handle_message(_group("hey"), ctx))
            await asyncio.sleep(0.02)
            during = _stored()
        await task
        return during

    assert asyncio.run(run()) == []
    assert _stored() == ["Alice: hey"]


# --- control commands ---


@pytest.fixture
def replies(monkeypatch):
    out: list[str] = []

    async def reply(update, text):
        out.append(text)

    async def status(send, scope):
        await send("STATUS")

    monkeypatch.setattr(tg, "_tg_reply", reply)
    monkeypatch.setattr(common, "run_status", status)
    return out


def _command(update, cmd="status"):
    ctx = SimpleNamespace(bot=None, args=[])
    asyncio.run(tg._make_telegram_cmd_handler(cmd)(update, ctx))


def test_control_commands_need_an_admin(settings, replies):
    settings(telegram_groups=[GROUP], telegram_admin_users=[ALICE])
    _command(_group("/status"))
    _command(_group("/status", uid=BOB))
    assert replies == ["STATUS", "/status is only for the bot's admin."]
    _command(_group("/help", uid=BOB), "help")
    assert replies[-1].startswith("Available commands:")


def test_group_member_is_not_admin_when_no_admin_is_set(settings, replies):
    settings(telegram_groups=[GROUP])
    _command(_group("/status", uid=BOB))
    _command(_group("/status"))
    assert replies == ["/status is only for the bot's admin.", "STATUS"]


def test_without_new_settings_commands_work_as_before(settings, replies):
    settings()
    _command(_update("/status"))
    _command(_update("/status", uid=BOB))
    assert replies == ["STATUS"]


def test_tagged_control_command_is_checked_too(settings, replies, turns):
    settings(telegram_groups=[GROUP], telegram_admin_users=[ALICE])
    _send(_group("@butler_bot /status", uid=BOB))
    assert replies == ["/status is only for the bot's admin."] and turns == []


# --- history: who can search it, and how long it is kept ---


def test_group_cannot_search_a_private_chat(settings):
    for scope in ("telegram-77", f"telegram-{GROUP}", "telegram-88"):
        history.turns_append(scope, [UserMessage("the gift is a bicycle")])

    def surfaces(scope):
        found = _in_scope(scope, lambda: search_conversation_history("bicycle"))
        short = _in_scope(scope, lambda: search_conversation_history("is"))
        assert {m["surface"] for m in short["matches"]} == {
            m["surface"] for m in found["matches"]
        }
        return {m["surface"] for m in found["matches"]}

    settings()
    assert len(surfaces("telegram-77")) == 3
    settings(telegram_groups=[GROUP])
    assert surfaces(f"telegram-{GROUP}") == {f"telegram-{GROUP}"}
    assert surfaces(None) == {f"telegram-{GROUP}"}
    assert surfaces("telegram-77") == {"telegram-77", f"telegram-{GROUP}"}


def test_prune_removes_old_rows_from_store_and_search(monkeypatch):
    monkeypatch.setattr(history, "_now", lambda: "2026-01-01T00:00:00+00:00")
    history.turns_append("telegram-1", [UserMessage("old picnic")])
    monkeypatch.setattr(history, "_now", lambda: "2026-03-01T00:00:00+00:00")
    history.turns_append("telegram-1", [UserMessage("new picnic")])
    assert history.prune_before("2026-02-01T00:00:00+00:00") == 1
    assert _user_texts("telegram-1") == ["new picnic"]
    assert [r[3] for r in history.search_messages("picnic", 10)] == ["new picnic"]


def test_retention_is_off_by_default(settings):
    settings()
    assert config.get_config().history_retention_days == 0


def test_group_rules_are_in_the_prompt_only_with_groups(settings):
    settings()
    assert "group chats" not in chat_loop._base_prompt()
    settings(telegram_groups=[GROUP])
    assert "group chats" in chat_loop._base_prompt()


def test_private_reminders_stay_out_of_the_group(settings):
    group, private = f"telegram-{GROUP}", "telegram-77"

    def create(scope, prompt, channel=None):
        return _in_scope(
            scope,
            lambda: create_heartbeat_action(
                kind="every", every=3600, prompt=prompt, channel=channel
            ),
        )

    def listed(scope):
        out = _in_scope(scope, list_heartbeat_actions)
        return {a["prompt"] for a in out["active"]}

    settings(telegram_groups=[GROUP])
    secret = create(private, "buy the gift")["action"]["id"]
    create(group, "water the plants")

    assert listed(group) == {"water the plants"}
    assert listed(private) == {"buy the gift", "water the plants"}
    for scope in (group, None):
        prompt = chat_loop.build_system_prompt("now", scope=scope)
        assert "water the plants" in prompt and "gift" not in prompt
    assert "gift" not in chat_loop.Session.load(group).system
    assert "gift" in chat_loop.Session.load(private).system

    # The group can neither cancel it nor post into the private chat.
    cancelled = _in_scope(group, lambda: cancel_heartbeat_action(secret))
    assert cancelled["status"] == "not_found"
    assert create(group, "hi", channel=private)["error"] == "channel_not_allowed"
    assert create(private, "party", channel=group)["status"] == "created"

    # Commands an admin may run in the group must not show it either.
    def shown(scope):
        out = []

        async def run():
            async def send(text):
                out.append(text)

            await common.run_status(send, scope)
            await common.run_heartbeat(send, scope, "")

        asyncio.run(run())
        assert all("water the plants" in text for text in out) and len(out) == 2
        return ["gift" in text for text in out]

    assert shown(group) == [False, False]
    assert shown(private) == [True, True]

    settings()  # without group listening: one user, everything visible
    assert shown(group) == [True, True]
    assert "buy the gift" in listed(group)
