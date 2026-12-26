"""Persona, language, family and tool allowlist (one codebase, several bots)."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import chat_loop
import config
import registry
import tools  # noqa: F401 registers the real tools
from frontends import common
from frontends import discord as dc
from frontends import telegram as tg
from messages import AssistantMessage, ToolCall, ToolResultMessage
from tools import manual


@pytest.fixture
def settings(cfg_file, write_config):
    def _apply(**fields):
        write_config(cfg_file, **fields)
        config.reset_cache()

    return _apply


# Digest of the prompt before persona/language became configurable. If you
# change the default wording on purpose, update it; the point is that adding
# instance settings never changes a bot that does not use them.
_DEFAULT_PROMPT_SHA256 = (
    "e50cad52a815960a9106fa0c2560ffd512337d918fcc7f964c362da65613cc65"
)


def test_default_prompt_is_unchanged():
    digest = hashlib.sha256(chat_loop._base_prompt().encode()).hexdigest()
    assert digest == _DEFAULT_PROMPT_SHA256


def test_persona_and_language_replace_the_defaults(settings):
    settings(persona="You are Alfred, a butler.", reply_language="Finnish")
    prompt = chat_loop._base_prompt()
    assert prompt.startswith("You are Alfred, a butler. Always reply in Finnish, even")
    assert "Metalclaw" not in prompt and "English" not in prompt


def test_household_is_in_the_prompt(settings):
    settings(
        home_location="Springfield",
        family=[{"name": "Alice", "birthday": "1980-05-15"}, {"name": "Bob"}],
    )
    prompt = chat_loop._base_prompt()
    assert "Home is in Springfield" in prompt
    assert "Household members: Alice (born 1980-05-15), Bob." in prompt


def test_family_typo_is_rejected(settings):
    settings(family=[{"name": "Alice", "birtday": "1980-05-15"}])
    with pytest.raises(ValueError, match="birtday"):
        config.get_config()


def test_no_allowlist_offers_every_unconditional_tool():
    unconditional = {n for n, t in registry.TOOLS.items() if t.configured is None}
    assert unconditional <= set(registry.available_tools())


def test_allowlist_limits_offered_tools_and_manual(settings):
    settings(allowed_tools=["weather", "roll_die"])
    assert set(registry.available_tools()) == {"weather", "roll_die"}
    appendix = manual._render_tools_appendix()
    assert "### weather" in appendix and "### read_email" not in appendix


def test_empty_allowlist_means_no_tools(settings):
    settings(allowed_tools=[])
    assert registry.available_tools() == {}


def test_blocked_tool_cannot_run(settings, monkeypatch):
    ran = []
    monkeypatch.setitem(
        registry.TOOLS,
        "secret_tool",
        registry.Tool(func=lambda: ran.append(1), schema={"type": "function"}),
    )
    settings(allowed_tools=["weather"])
    out = chat_loop._run_tool("secret_tool", {})
    assert isinstance(out, str) and out.startswith("Error:")
    assert ran == []


def test_unconfigured_tool_is_hidden_and_cannot_run(settings, monkeypatch):
    monkeypatch.setitem(
        registry.TOOLS,
        "needs_home",
        registry.Tool(
            func=lambda: "ran",
            schema={"type": "function"},
            configured=lambda cfg: bool(cfg.home_location),
        ),
    )
    settings()
    assert "needs_home" not in registry.available_tools()
    assert str(chat_loop._run_tool("needs_home", {})).startswith("Error:")
    settings(home_location="Springfield")
    assert "needs_home" in registry.available_tools()
    assert chat_loop._run_tool("needs_home", {}) == "ran"


def test_prompt_does_not_mention_blocked_tools(settings):
    settings(allowed_tools=["weather"])
    prompt = chat_loop._base_prompt()
    for name in ("add_user_fact", "create_heartbeat_action", "read_manual"):
        assert name not in prompt


@pytest.mark.parametrize(
    "cmd", ["memory", "remember", "forget", "manual", "heartbeat", "big", "mail"]
)
def test_slash_commands_follow_the_allowlist(settings, cmd):
    settings()
    assert common.is_command_allowed(cmd)
    settings(allowed_tools=["weather"])
    assert not common.is_command_allowed(cmd)
    for free in ("weather", "help", "new", "status"):
        assert common.is_command_allowed(free)


def test_blocked_command_is_refused_on_both_frontends(settings, monkeypatch):
    settings(allowed_tools=["weather"])
    sent = []

    async def tg_reply(update, text):
        sent.append(text)

    async def dc_send(channel, text, **_):
        sent.append(text)

    async def leak(*_a, **_k):
        raise AssertionError("memory was read")

    monkeypatch.setattr(tg, "_tg_reply", tg_reply)
    monkeypatch.setattr(dc, "_discord_send", dc_send)
    monkeypatch.setattr(common, "run_memory", leak)
    update = Mock(effective_chat=SimpleNamespace(id=1))
    message = Mock(channel=SimpleNamespace(id=2))
    asyncio.run(tg._telegram_dispatch_command(update, "memory", ""))
    asyncio.run(dc._discord_dispatch_command(message, "memory", ""))
    assert sent == ["/memory is not available here."] * 2


@pytest.mark.parametrize("count", [1, 2])  # sequential and parallel paths
def test_tool_not_offered_in_a_turn_cannot_run(settings, monkeypatch, count):
    settings()
    ran = []
    monkeypatch.setitem(
        registry.TOOLS,
        "hidden_tool",
        registry.Tool(
            func=lambda **_: ran.append(1),
            schema={"type": "function"},
            parallel_safe=True,
        ),
    )
    calls = tuple(ToolCall(f"c{i}", "hidden_tool", {"i": i}) for i in range(count))
    replies = iter([AssistantMessage("", tool_calls=calls), AssistantMessage("done")])

    class _Provider:
        name = "fake"

        def chat_once(self, *_):
            return next(replies)

    session = chat_loop.Session(system="s")
    session.append_user("x")
    out = chat_loop._chat_with_provider(_Provider(), session, only_tools=frozenset())
    assert out == "done" and ran == []
    result = session.history[2]
    assert isinstance(result, ToolResultMessage)
    assert "unknown tool" in result.content
