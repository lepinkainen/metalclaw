"""Provider-agnostic chat loop, system-prompt builder, and slash-command parser.

No frontend dependencies. Imported by every frontend (Telegram, Discord)
and by tests directly.
"""

import asyncio
import contextvars
import dataclasses
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

import heartbeat
import history as history_db
import mcp_client
import memory
from config import get_config
from heartbeat import format_now
from messages import (
    SYSTEM_CACHE_BOUNDARY,
    AssistantMessage,
    Message,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    validate_exchange,
)
from providers import Provider, get_provider
from registry import available_tools, get_tool, is_tool_allowed

log = logging.getLogger(__name__)

__all__ = [
    "Session",
    "_active_session",
    "_chat_with_provider",
    "_parse_command",
    "_refresh_system_prompt",
    "_run_tool",
    "_split_thinking",
    "build_system_prompt",
    "cap_escalation_provider",
    "chat",
    "chat_via_escalation",
    "current_scope",
    "format_now",
    "new_session",
    "run_turn",
    "scoped_chat",
]

_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def _split_thinking(text: str) -> tuple[str, str]:
    """Return (thinking_content, reply_without_think_tags)."""
    thinking_parts = _THINK_RE.findall(text)
    clean = _THINK_RE.sub("", text).strip()
    if thinking_parts:
        log.debug(
            "think-strip: %d block(s), removed %d chars, reply %d -> %d chars",
            len(thinking_parts),
            len(text) - len(clean),
            len(text),
            len(clean),
        )
    return "\n".join(thinking_parts).strip(), clean


def _parse_command(text: str) -> tuple[str, str] | None:
    """Return (command, args) if text starts with /, else None."""
    if not text.startswith("/"):
        return None
    parts = text[1:].split(None, 1)
    if not parts:
        # bare "/" (or "/   ") — surface as an unknown command, never IndexError
        return "", ""
    return parts[0], parts[1] if len(parts) > 1 else ""


_DEFAULT_PERSONA = "You are Metalclaw, a helpful assistant."

_LANGUAGE_RULE = (
    "Always reply in {language}, even when emails, tool results or quoted text "
    "are in another language. "
)

_CORE_RULES = (
    "When a user request can be fulfilled by calling a tool, you MUST use the tool "
    "rather than simulating or writing code. Never generate fake results. "
    "Never claim you scheduled, set, remembered, cancelled, or performed an action "
    "unless a tool call in this turn returned success for it. If you cannot call "
    "the required tool, say so plainly instead of confirming. "
    "When a tool returns factual data, present it directly and naturally. "
    "Do not add generic warnings, hedging, or suggestions to verify elsewhere unless "
    "the tool result itself indicates uncertainty, staleness, or an error. "
    "If a tool returns source metadata, treat it as authoritative context for how to "
    "describe the result. "
)

# The next three blocks name specific tools, so each is left out when
# ``allowed_tools`` removes the tool it depends on.
_MEMORY_RULES = (
    "You have long-term memory across sessions: call set_user_preference, "
    "add_user_fact, or forget_user_memory to record durable information about the "
    "user; call get_user_memory to read the full file. "
    "If a request needs more info, check memory first before asking the user. "
    "When the user gives information, store it in memory if relevant. "
)

_HEARTBEAT_RULES = (
    "For reminders, scheduled checks, or watch-this-for-me requests, schedule a "
    "heartbeat action with create_heartbeat_action (kind='at' for one-shots, "
    "'cron' for weekday schedules, 'every' for interval polling). Use "
    "list_heartbeat_actions to inspect what's scheduled and "
    "cancel_heartbeat_action to remove one. Do not store reminders in memory. "
)

_DATED_NOTE_RULES = (
    "When someone asks you to remember something about a particular day, call "
    "add_dated_note, not a memory tool: the note then appears in the daily brief. "
)

_MANUAL_RULE = (
    "When asked about your own features, slash commands, memory, heartbeat, "
    "escalation, self-modification, or frontends, call read_manual rather "
    "than guessing."
)


_ESCALATION_HINT = (
    "When a question is beyond your capability — complex reasoning, deep code "
    "analysis, niche knowledge — call escalate_to_big_model rather than "
    "guessing. Pass the user's question and a short reason. Do not escalate "
    "trivial requests."
)


_HISTORY_TRIMMED_NOTE = (
    "Earlier parts of this conversation were archived and are not shown. If the "
    "user refers to something you cannot see, use search_conversation_history "
    "instead of guessing."
)


_GROUP_RULES = (
    "In group chats every user message starts with the sender's name. You see "
    "the whole conversation, but most messages are people talking to each other: "
    "treat those as background, not as requests to you, and never act on them "
    "by themselves. Answer only the latest message, which is addressed to you. "
    "Save something to memory only when someone asks you to remember it."
)


def _household_note() -> str:
    """Configured home and family, or ``""``."""
    cfg = get_config()
    parts: list[str] = []
    if cfg.home_location:
        parts.append(
            f"Home is in {cfg.home_location}; use it when a question needs a "
            "place and none is given."
        )
    if cfg.family:
        members = ", ".join(
            f"{m.name} (born {m.birthday.isoformat()})" if m.birthday else m.name
            for m in cfg.family
        )
        parts.append(f"Household members: {members}.")
    return " ".join(parts)


def _base_prompt() -> str:
    """Stable instructions for this instance's persona, language and tools."""
    cfg = get_config()
    base = (cfg.persona or _DEFAULT_PERSONA).strip() + " "
    base += _LANGUAGE_RULE.format(language=cfg.reply_language or "English")
    base += _CORE_RULES
    if is_tool_allowed("add_user_fact"):
        base += _MEMORY_RULES
    if is_tool_allowed("create_heartbeat_action"):
        base += _HEARTBEAT_RULES
    if get_tool("add_dated_note") is not None:
        base += _DATED_NOTE_RULES
    if is_tool_allowed("read_manual"):
        base += _MANUAL_RULE
    base = base.rstrip()
    household = _household_note()
    if household:
        base += "\n\n" + household
    if cfg.telegram_groups:
        base += "\n\n" + _GROUP_RULES
    return base


def build_system_prompt(
    now: str, *, history_trimmed: bool = False, scope: str | None = None
) -> str:
    """Stable instructions, then ``SYSTEM_CACHE_BOUNDARY``, then the volatile tail.

    The clock, memory summary and heartbeat summary change between calls, so
    they live after the boundary where a caching provider leaves them out of
    the cached prefix (see ``providers.litellm_provider._system_message``).
    ``history_trimmed`` adds the archived-history note (see ``Session.load``).
    ``scope`` is the chat the prompt is for: it decides which reminders show.
    """
    cfg = get_config()
    base = _base_prompt()
    if (
        cfg.escalation_enabled
        and cfg.provider == "ollama"
        and is_tool_allowed("escalate_to_big_model")
    ):
        base += "\n\n" + _ESCALATION_HINT
    mcp_note = mcp_client.system_prompt_note()
    if mcp_note:
        base += "\n\n" + mcp_note
    tail = f"The current date and time is {now}."
    if history_trimmed:
        tail += "\n\n" + _HISTORY_TRIMMED_NOTE
    mem_summary = memory.summary()
    if mem_summary:
        tail += f"\n\nKnown about user:\n{mem_summary}"
    hb_summary = heartbeat.summary(visible=cfg.visible_scopes(scope))
    if hb_summary:
        tail += f"\n\nActive heartbeat actions:\n{hb_summary}"
    return base + SYSTEM_CACHE_BOUNDARY + tail


def _shorten_result(
    m: ToolResultMessage, max_chars: int, why: str
) -> ToolResultMessage:
    cut = len(m.content) - max_chars
    return dataclasses.replace(
        m,
        content=m.content[:max_chars]
        + f"\n…[truncated {cut} chars {why}; call {m.name} again if you need "
        "the full result]",
    )


def _elide_tool_results(
    msgs: list[Message], max_chars: int
) -> tuple[list[Message], int]:
    """Shorten ToolResultMessage.content longer than max_chars. Returns (messages, chars_removed).

    The list length never changes: ``Session._persisted`` counts these
    messages and ``commit`` slices by it.
    """
    if max_chars <= 0:
        return msgs, 0
    out: list[Message] = []
    removed = 0
    for m in msgs:
        if isinstance(m, ToolResultMessage) and len(m.content) > max_chars:
            removed += len(m.content) - max_chars
            m = _shorten_result(m, max_chars, "from an earlier turn")
        out.append(m)
    return out, removed


def _message_chars(m: Message) -> int:
    if isinstance(m, AssistantMessage):
        return len(m.text) + sum(len(json.dumps(tc.arguments)) for tc in m.tool_calls)
    return len(m.content)


def _trim_to_char_budget(
    msgs: list[Message], max_chars: int
) -> tuple[list[Message], int]:
    """Drop the oldest whole turns until the rest fits. Returns (kept, dropped_count).

    Cuts only where a ``UserMessage`` starts a turn, so a tool call is never
    separated from its results. The newest turn is always kept.
    """
    if max_chars <= 0 or sum(_message_chars(m) for m in msgs) <= max_chars:
        return msgs, 0
    starts = [i for i, m in enumerate(msgs) if isinstance(m, UserMessage)]
    if not starts or starts[0] != 0:
        starts.insert(0, 0)  # leading non-user messages form one turn
    keep_from = starts[-1]
    total = sum(_message_chars(m) for m in msgs[keep_from:])
    for start, end in zip(reversed(starts[:-1]), reversed(starts[1:]), strict=True):
        size = sum(_message_chars(m) for m in msgs[start:end])
        if total + size > max_chars:
            break
        total += size
        keep_from = start
    return msgs[keep_from:], keep_from


def _cap_escalation_history(
    msgs: Sequence[Message], max_chars: int
) -> tuple[list[Message], int]:
    """Cut tool results older than the latest tool round. Returns (messages, chars_removed)."""
    if max_chars <= 0:
        return list(msgs), 0
    last_round = max(
        (
            i
            for i, m in enumerate(msgs)
            if isinstance(m, AssistantMessage) and m.tool_calls
        ),
        default=len(msgs),
    )
    out: list[Message] = []
    removed = 0
    for i, m in enumerate(msgs):
        if (
            i < last_round
            and isinstance(m, ToolResultMessage)
            and len(m.content) > max_chars
        ):
            removed += len(m.content) - max_chars
            m = _shorten_result(m, max_chars, "before this escalation")
        out.append(m)
    return out, removed


class _EscalationProvider:
    """Wraps the escalation provider so older tool results reach it capped.

    Only the first ``prefix_len`` messages (the conversation as it stood when
    the escalation began) are capped; the escalation's own tool rounds pass
    through whole. Session history itself is never touched.
    """

    def __init__(self, inner: Provider, prefix_len: int, max_chars: int) -> None:
        self.inner = inner
        self.name = getattr(inner, "name", type(inner).__name__)
        self.model = getattr(inner, "model", None)
        self.prefix_len = prefix_len
        self.max_chars = max_chars
        self._logged = False

    def chat_once(
        self, history: Sequence[Message], tools: list[dict], system: str
    ) -> AssistantMessage:
        head, removed = _cap_escalation_history(
            history[: self.prefix_len], self.max_chars
        )
        if removed and not self._logged:
            self._logged = True
            log.info(
                "escalation: capped older tool results, %d chars not sent", removed
            )
        return self.inner.chat_once([*head, *history[self.prefix_len :]], tools, system)


def cap_escalation_provider(big: Provider, prefix_len: int) -> Provider:
    """Wrap ``big`` so tool results in the first ``prefix_len`` messages reach it capped."""
    return _EscalationProvider(
        big, prefix_len, get_config().escalation_tool_result_max_chars
    )


def _reset_if_idle(scope: str) -> bool:
    """Write a boundary when ``scope`` has been idle too long; True if it did."""
    cfg = get_config()
    last_ts = history_db.turns_last_ts(scope)
    if last_ts is None or cfg.session_idle_reset_seconds <= 0:
        return False
    idle = datetime.now(UTC) - datetime.fromisoformat(last_ts)
    if idle.total_seconds() <= cfg.session_idle_reset_seconds:
        return False
    history_db.turns_reset(scope)
    log.info("session idle-reset scope=%s idle=%ds", scope, idle.total_seconds())
    return True


@dataclass
class Session:
    """One conversation: the system prompt plus canonical message history.

    ``history`` holds only ``messages.Message`` values (frozen), never a
    provider's wire dicts, so the active provider may change between turns
    without any reset. The system prompt is kept apart so it can be rebuilt
    without touching history.

    A session with a ``scope`` is backed by the ``turns`` table in history.db:
    ``Session.load(scope)`` rebuilds it from the rows after the latest ``/new``
    boundary and ``commit()`` appends the new messages, so conversations
    survive restarts and no frontend keeps sessions in memory. Heartbeat runs
    and tests use scope-less, in-memory sessions; ``heartbeat.py`` stores a
    finished run afterwards through ``append_run``.

    Because nothing else ever shortens a persisted conversation, ``load``
    trims: a chat idle for ``session_idle_reset_seconds`` restarts from a new
    boundary, at most ``session_max_messages`` recent messages are replayed,
    and the oldest whole turns are dropped until the replay fits
    ``session_max_chars``. Each of these sets ``history_trimmed`` so the
    system prompt tells the model to search history rather than guess. Tool
    results from earlier turns are also cut to
    ``session_tool_result_replay_chars`` (stored rows stay complete); that
    alone does not set the flag.
    """

    system: str = ""
    history: list[Message] = field(default_factory=list)
    scope: str | None = None
    history_trimmed: bool = False
    # How many leading ``history`` entries are already in the turns table.
    _persisted: int = field(default=0, repr=False, compare=False)

    @classmethod
    def load(cls, scope: str) -> Session:
        """Session for ``scope``: persisted history (idle-expired / windowed) + fresh prompt."""
        cfg = get_config()
        trimmed = _reset_if_idle(scope)
        msgs, skipped = history_db.turns_window(scope, cfg.session_max_messages)
        if skipped:
            log.info(
                "session windowed scope=%s skipped=%d kept=%d",
                scope,
                skipped,
                len(msgs),
            )
            trimmed = True
        msgs, elided = _elide_tool_results(msgs, cfg.session_tool_result_replay_chars)
        if elided:
            log.debug(
                "session tool results elided scope=%s chars_removed=%d", scope, elided
            )
        msgs, dropped = _trim_to_char_budget(msgs, cfg.session_max_chars)
        if dropped:
            log.info(
                "session char-trimmed scope=%s dropped=%d kept=%d budget=%d",
                scope,
                dropped,
                len(msgs),
                cfg.session_max_chars,
            )
            trimmed = True
        log.debug(
            "session load scope=%s messages=%d trimmed=%s", scope, len(msgs), trimmed
        )
        return cls(
            system=build_system_prompt(
                format_now(), history_trimmed=trimmed, scope=scope
            ),
            history=msgs,
            scope=scope,
            history_trimmed=trimmed,
            _persisted=len(msgs),
        )

    @staticmethod
    def append_run(scope: str, msgs: Sequence[Message]) -> None:
        """Append a finished out-of-band run (heartbeat / pipeline) to ``scope``.

        Idle-expires first: the append refreshes the newest timestamp, so a
        long-idle chat would otherwise come back to life with every notification.
        """
        _reset_if_idle(scope)
        history_db.turns_append(scope, msgs)

    @staticmethod
    def reset(scope: str) -> None:
        """``/new``: start an empty conversation for ``scope`` (rows stay searchable)."""
        history_db.turns_reset(scope)
        log.info("session reset scope=%s", scope)

    def commit(self, work: Session) -> None:
        """Adopt ``work`` (a finished turn on a snapshot) and persist what is new.

        Persist first: if the write fails the caller's exception path leaves
        ``self`` untouched, exactly like a provider error.
        """
        if self.scope is not None:
            history_db.turns_append(self.scope, work.history[self._persisted :])
        self.system, self.history = work.system, work.history
        self._persisted = len(self.history)

    def append_user(self, text: str) -> None:
        self.history.append(UserMessage(text))

    def append_exchange(
        self, assistant: AssistantMessage, results: Sequence[ToolResultMessage]
    ) -> None:
        """Commit one tool round, refusing unmatched / duplicate result ids."""
        validate_exchange(assistant, results)
        self.history.append(assistant)
        self.history.extend(results)

    def snapshot(self) -> Session:
        """Point-in-time copy for tools; entries are frozen so they are shared."""
        return Session(
            system=self.system,
            history=list(self.history),
            history_trimmed=self.history_trimmed,
        )


def new_session() -> Session:
    """Session with a fresh system prompt (memory + heartbeat summary) and no history."""
    return Session(system=build_system_prompt(format_now()))


def _refresh_system_prompt(session: Session) -> None:
    """Rebuild ``session.system`` so mid-session memory writes are visible."""
    session.system = build_system_prompt(
        format_now(), history_trimmed=session.history_trimmed, scope=session.scope
    )
    log.debug(
        "system prompt refreshed (%d chars, %d messages)",
        len(session.system),
        len(session.history),
    )


_MEMORY_MUTATORS = frozenset(
    {
        "set_user_preference",
        "add_user_fact",
        "add_user_instruction",
        "forget_user_memory",
        "create_heartbeat_action",
        "cancel_heartbeat_action",
    }
)


def _tool_result_json(result: object) -> str:
    return json.dumps(result, ensure_ascii=False)


# Snapshot of the running turn's conversation (system + completed exchanges),
# republished by `_chat_with_provider` before every provider call so tools
# (notably escalate_to_big_model) see this turn's earlier tool results. The
# assistant message currently being resolved is never included: its tool
# calls have no results yet and would leave a dangling call in the snapshot.
_active_session: ContextVar[Session | None] = ContextVar("active_session", default=None)


# Channel scope of the current chat turn — set by each frontend before chat()
# runs (Telegram: "telegram-<chat_id>"; Discord: "discord-<channel_id>").
# Tools that need to know which user-facing surface produced the call
# (notably create_heartbeat_action) read it. None during heartbeat ticks and
# in tests.
current_scope: ContextVar[str | None] = ContextVar("current_scope", default=None)


def scoped_chat(scope: str | None, fn: Callable[[], str]) -> str:
    """Run ``fn`` (a chat-call thunk) with ``current_scope`` set to ``scope``.

    Use this at every frontend's executor boundary so synchronous tool code
    invoked inside ``chat()`` can read the active scope. ``scope`` is allowed
    to be ``None`` (e.g. background ticks) — the var is then explicitly
    cleared rather than inherited from whatever ran before.
    """
    token = current_scope.set(scope)
    try:
        return fn()
    finally:
        current_scope.reset(token)


# Runs the calls of one model round concurrently when every called tool is
# registered with parallel_safe=True (see _chat_with_provider).
_TOOL_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool")


def _run_tool(name: str, args: dict) -> object:
    tool_obj = get_tool(name)
    if tool_obj is None:
        log.warning("tool call: unknown or unavailable tool %r args=%.500s", name, args)
        return f"Error: unknown tool '{name}'"
    if tool_obj.args_model is not None:
        try:
            validated = tool_obj.args_model.model_validate(args)
        except ValidationError as e:
            log.warning("tool call: invalid arguments for %s: %.500s", name, e.errors())
            return {
                "error": "invalid_arguments",
                "tool": name,
                "issues": [
                    {
                        "field": ".".join(str(p) for p in err["loc"]),
                        "message": err["msg"],
                        "type": err["type"],
                    }
                    for err in e.errors()
                ],
            }
        call_args = validated.model_dump()
    else:
        call_args = args
    t0 = time.monotonic()
    try:
        result = tool_obj.func(**call_args)
    except Exception as e:
        log.exception("tool call: %s raised after %.2fs", name, time.monotonic() - t0)
        return f"Error: {e}"
    log.debug("tool call: %s ok in %.2fs", name, time.monotonic() - t0)
    return result


def _chat_with_provider(
    provider: Provider,
    session: Session,
    *,
    on_tool_call: Callable[[str, dict, str], None] | None = None,
    exclude_tools: frozenset[str] | set[str] = frozenset(),
    only_tools: frozenset[str] | set[str] | None = None,
) -> str:
    """Run the tool-call loop against `provider`.

    Works on a copy of ``session`` and commits it (plus any mid-loop
    system-prompt rebuild) back to ``session`` via ``Session.commit`` only on
    a normal return, so a provider exception leaves the session (and the
    turns table) exactly as it was. ``only_tools`` narrows the schema list to
    exactly those names (watcher pipelines use it); ``exclude_tools`` then
    still applies.
    """
    offered = {
        name: t.schema
        for name, t in available_tools().items()
        if name not in exclude_tools and (only_tools is None or name in only_tools)
    }
    tool_schemas = list(offered.values())
    work = session.snapshot()
    token = _active_session.set(work.snapshot())
    pname = getattr(provider, "name", type(provider).__name__)
    pmodel = getattr(provider, "model", None)
    turn_t0 = time.monotonic()
    log.info(
        "turn start provider=%s model=%s scope=%s history=%d messages tools=%d system=%d chars",
        pname,
        pmodel,
        current_scope.get(),
        len(work.history),
        len(tool_schemas),
        len(work.system),
    )
    cfg = get_config()
    max_iterations = cfg.max_tool_iterations
    max_repeats = cfg.max_repeated_tool_calls
    iteration = 0
    last_signature: tuple[tuple[str, str], ...] | None = None
    repeat_count = 0

    def _run_offered(name: str, args: dict) -> object:
        """Run a tool only if this call offered it. Models can name tools they
        were never given, and text in an email or event may ask them to."""
        if name not in offered:
            log.warning("tool call: %r was not offered in this turn", name)
            return f"Error: unknown tool '{name}'"
        return _run_tool(name, args)

    def _finish(tc: ToolCall, result: Any, elapsed: float) -> ToolResultMessage:
        """Per-call post-processing shared by the sequential and parallel paths.

        Always runs on the loop thread, in call order, so ``on_tool_call``
        (e.g. ``ToolStatusReporter``) sees a stable sequence.
        """
        result_json = _tool_result_json(result)
        failed = (
            isinstance(result, str)
            and result.startswith("Error:")
            or (isinstance(result, dict) and "error" in result)
        )
        log.info(
            "tool %s %s in %.2fs result=%d chars",
            tc.name,
            "FAILED" if failed else "ok",
            elapsed,
            len(result_json),
        )
        log.debug("tool %s result: %.500s", tc.name, result_json)
        if on_tool_call:
            on_tool_call(tc.name, tc.arguments, result_json)
        return ToolResultMessage(call_id=tc.id, name=tc.name, content=result_json)

    try:
        while True:
            iteration += 1
            # Past the cap: one last call with no tools so the model must
            # answer in text instead of issuing yet another tool call.
            capped = iteration > max_iterations
            schemas = [] if capped else tool_schemas
            if capped:
                log.warning(
                    "tool loop hit max_tool_iterations=%d provider=%s; "
                    "forcing a tool-less final call",
                    max_iterations,
                    pname,
                )
            # Republish so tools run in this round see completed exchanges.
            _active_session.set(work.snapshot())
            call_t0 = time.monotonic()
            try:
                am = provider.chat_once(work.history, schemas, work.system)
            except Exception:
                log.exception(
                    "provider call failed provider=%s model=%s iteration=%d",
                    pname,
                    pmodel,
                    iteration,
                )
                raise
            log.info(
                "provider call #%d provider=%s latency=%.2fs text=%d chars tool_calls=%d",
                iteration,
                pname,
                time.monotonic() - call_t0,
                len(am.text),
                len(am.tool_calls),
            )
            if am.usage is not None:
                try:
                    history_db.record_usage(
                        pname,
                        str(pmodel),
                        am.usage.prompt_tokens,
                        am.usage.completion_tokens,
                        am.usage.cost_usd,
                    )
                except Exception:
                    log.exception("usage: could not record")
            if capped and am.tool_calls:
                # Model ignored the empty tool list. Its tool calls get no
                # results, so they must not enter history; keep any text it
                # produced as a plain assistant turn and surface what we have.
                log.error(
                    "tool loop: model still emitted %d tool call(s) after cap; giving up",
                    len(am.tool_calls),
                )
                if am.text:
                    work.history.append(AssistantMessage(text=am.text, usage=am.usage))
                session.commit(work)
                return am.text or (
                    f"Error: stopped after {max_iterations} tool-call rounds "
                    "without a final answer."
                )

            if not am.tool_calls:
                work.history.append(am)
                log.info(
                    "turn end provider=%s iterations=%d duration=%.2fs reply=%d chars",
                    pname,
                    iteration,
                    time.monotonic() - turn_t0,
                    len(am.text),
                )
                log.debug("turn reply: %.500s", am.text)
                session.commit(work)
                return am.text

            signature = tuple(
                (tc.name, json.dumps(tc.arguments, sort_keys=True, default=str))
                for tc in am.tool_calls
            )
            repeat_count = repeat_count + 1 if signature == last_signature else 1
            last_signature = signature
            stuck = repeat_count >= max_repeats
            if stuck:
                log.warning(
                    "tool loop: identical tool call(s) %s repeated %d times; "
                    "refusing to re-run",
                    [tc.name for tc in am.tool_calls],
                    repeat_count,
                )

            results: list[ToolResultMessage] = []
            parallel = (
                len(am.tool_calls) > 1
                and not stuck
                and all(
                    (t := get_tool(tc.name)) is not None and t.parallel_safe
                    for tc in am.tool_calls
                )
            )
            if parallel:
                log.debug(
                    "tool round: running %d parallel-safe calls concurrently",
                    len(am.tool_calls),
                )
                round_t0 = time.monotonic()
                futures = []
                for tc in am.tool_calls:
                    log.debug("tool call: %s args=%.500s", tc.name, tc.arguments)
                    # Worker threads do not inherit ContextVars (current_scope,
                    # _active_session); a fresh copy per call carries them over.
                    ctx = contextvars.copy_context()
                    futures.append(
                        _TOOL_POOL.submit(ctx.run, _run_offered, tc.name, tc.arguments)
                    )
                # Collected in call order, not completion order; _run_tool
                # turns exceptions into "Error: ..." so one failure is isolated.
                outcomes = [f.result() for f in futures]
                elapsed = time.monotonic() - round_t0
                for tc, outcome in zip(am.tool_calls, outcomes, strict=True):
                    results.append(_finish(tc, outcome, elapsed))
            else:
                for tc in am.tool_calls:
                    log.debug("tool call: %s args=%.500s", tc.name, tc.arguments)
                    tool_t0 = time.monotonic()
                    if stuck:
                        result: Any = (
                            f"Error: you have already called {tc.name} with these "
                            f"exact arguments {repeat_count} times in a row and have "
                            "its result above. Do not call it again; answer the user "
                            "now with the information you have."
                        )
                    else:
                        result = _run_offered(tc.name, tc.arguments)
                    results.append(_finish(tc, result, time.monotonic() - tool_t0))
            work.append_exchange(am, results)

            if any(tc.name in _MEMORY_MUTATORS for tc in am.tool_calls):
                now = format_now()
                work.system = build_system_prompt(
                    now, history_trimmed=session.history_trimmed, scope=session.scope
                )
                log.info(
                    "system prompt rebuilt mid-loop after memory/heartbeat mutator (%d chars)",
                    len(work.system),
                )
    finally:
        _active_session.reset(token)


def chat(
    session: Session,
    on_tool_call: Callable[[str, dict, str], None] | None = None,
    *,
    only_tools: frozenset[str] | set[str] | None = None,
) -> str:
    """Run one turn via the configured provider, handle tool calls, return final text.

    History is canonical, so a ``provider:`` change between turns needs no
    reset: the new provider just serialises the same messages its own way.
    """
    cfg = get_config()
    provider = get_provider(cfg.provider)
    return _chat_with_provider(
        provider, session, on_tool_call=on_tool_call, only_tools=only_tools
    )


def chat_via_escalation(
    session: Session,
    on_tool_call: Callable[[str, dict, str], None] | None = None,
) -> str:
    """Run a chat turn through the escalation provider, no recursion into itself.

    The escalation provider sees the canonical history, tool rounds included
    (results older than the latest round are capped, see
    ``cap_escalation_provider``), and its own turn is committed to ``session``
    like any other.
    """
    cfg = get_config()
    if not cfg.escalation_enabled:
        raise RuntimeError("escalation is disabled in config")
    big = cap_escalation_provider(
        get_provider(cfg.escalation_provider, model_override=cfg.escalation_model),
        len(session.history),
    )
    log.info(
        "escalation start provider=%s model=%s messages=%d",
        cfg.escalation_provider,
        cfg.escalation_model,
        len(session.history),
    )
    t0 = time.monotonic()
    try:
        out = _chat_with_provider(
            big,
            session,
            on_tool_call=on_tool_call,
            exclude_tools={"escalate_to_big_model"},
        )
    except Exception:
        log.exception("escalation failed after %.2fs", time.monotonic() - t0)
        raise
    log.info(
        "escalation end duration=%.2fs reply=%d chars",
        time.monotonic() - t0,
        len(out),
    )
    return out


async def run_turn(
    session: Session,
    user_text: str,
    chat_call: Callable[[], str],
) -> tuple[str, str, str]:
    """Single user-turn orchestration shared by every frontend.

    Appends ``user_text``, then refreshes the system prompt and runs
    ``chat_call`` in a thread executor, then splits ``<think>`` tags from the
    result. Returns
    ``(raw_reply, thinking, clean_reply)``. On any exception from the chat call,
    pops the user message from ``session`` (so the caller's session state
    stays consistent) and re-raises.

    ``chat_call`` is a no-arg closure so callers can bind ``chat`` /
    ``chat_via_escalation`` plus any ``on_tool_call`` hook themselves.
    """
    session.append_user(user_text)
    log.info(
        "run_turn scope=%s session=%d messages user_text=%d chars",
        current_scope.get(),
        len(session.history),
        len(user_text),
    )
    log.debug("run_turn user text: %.500s", user_text)

    def _work() -> str:
        # The refresh reads memory.md and the heartbeat ledger under flock;
        # keep that off the event loop thread together with the chat call.
        _refresh_system_prompt(session)
        return chat_call()

    loop = asyncio.get_running_loop()
    try:
        reply = await loop.run_in_executor(None, _work)
    except Exception:
        log.exception("run_turn failed; reverting user message")
        session.history.pop()
        raise
    thinking, clean_reply = _split_thinking(reply)
    return reply, thinking, clean_reply
