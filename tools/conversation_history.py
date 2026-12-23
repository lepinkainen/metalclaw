import logging
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

import history
from config import get_config
from registry import tool

log = logging.getLogger(__name__)

_CONTENT_LIMIT = 500


def _excerpt(content: str, query: str) -> str:
    """``content`` cut to ~_CONTENT_LIMIT chars around the first match of ``query``."""
    if len(content) <= _CONTENT_LIMIT:
        return content
    hit = max(content.lower().find(query.lower()), 0)
    start = max(0, min(hit - _CONTENT_LIMIT // 4, len(content) - _CONTENT_LIMIT))
    end = start + _CONTENT_LIMIT
    return (
        ("…" if start else "")
        + content[start:end]
        + ("…" if end < len(content) else "")
    )


def _searchable_sessions() -> set[str] | None:
    """Conversations the current chat may search; None = all.

    With group listening on, several people talk to the bot, so a private chat
    must not be searchable from the group (or from a scheduled run, which may
    post there). A private chat still sees itself and the groups.
    """
    groups = get_config().telegram_groups
    if groups is None:
        return None
    import chat_loop  # local: chat_loop is not importable at registration time

    sessions = {f"telegram-{chat_id}" for chat_id in groups}
    if (scope := chat_loop.current_scope.get()) is not None:
        sessions.add(scope)
    return sessions


class _SearchConversationHistoryArgs(BaseModel):
    query: str = Field(description="Text to look for (case-insensitive substring).")
    limit: int = Field(
        default=10,
        description="Maximum number of messages to return (default 10, max 50).",
    )


@tool(
    description=(
        "Search past conversations (Telegram, Discord) for a substring: user "
        "messages, assistant replies, tool outputs (role tool_result) and the "
        "automatic notifications / scheduled runs you sent (e.g. mail summaries). "
        "Returns matches newest first with local timestamp, surface, role and an "
        "excerpt around the match. Surface heartbeat-<id> is a scheduled run that "
        "sent nothing. Use when the user asks what they or you said or sent "
        "earlier, or refers to a past conversation or notification."
    ),
    args=_SearchConversationHistoryArgs,
    parallel_safe=True,
)
def search_conversation_history(query: str, limit: int = 10) -> dict[str, Any]:
    limit = max(1, min(limit, 50))
    log.info("search_conversation_history query=%r limit=%d", query, limit)
    rows = history.search_messages(query, limit, _searchable_sessions())
    log.info("search_conversation_history matches=%d", len(rows))
    return {
        "matches": [
            {
                "ts": datetime.fromisoformat(ts)
                .astimezone()
                .strftime("%Y-%m-%d %H:%M"),
                # Legacy CLI rows are bare timestamps; others are "<surface>-<id>".
                "surface": session if "-" in session else "cli",
                "role": role,
                "content": _excerpt(content, query),
            }
            for ts, session, role, content in rows
        ]
    }
