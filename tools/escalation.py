import logging
from typing import Any

from pydantic import BaseModel, Field

from config import get_config
from messages import ToolResultMessage, UserMessage
from registry import tool

log = logging.getLogger(__name__)

_ESCALATION_NOTE = (
    "A smaller local assistant escalated this turn to you. Answer the user's "
    "latest request; your reply is handed back to the local assistant.\n"
    "Escalation reason: {reason}\n"
    "Local assistant's restatement of the request: {query}"
)


class _EscalateArgs(BaseModel):
    query: str = Field(description="The user's question or task, restated.")
    reason: str = Field(description="Why you are escalating instead of answering.")


@tool(
    description=(
        "Escalate to a more capable cloud model. Use ONLY when you genuinely "
        "cannot answer or the task needs reasoning beyond your capability. "
        "Pass the user's question and a brief reason. Do NOT use for trivial "
        "requests."
    ),
    args=_EscalateArgs,
)
def escalate_to_big_model(query: str, reason: str) -> dict[str, Any]:
    cfg = get_config()
    log.info("escalate_to_big_model reason=%.200s query=%.200s", reason, query)
    if not cfg.escalation_enabled:
        log.warning("escalate_to_big_model called but escalation disabled")
        return {"status": "disabled", "message": "Escalation disabled in config."}

    # Lazy import: chat_loop -> registry -> tools (this package) is a cycle
    # at import time. Only resolves once the call actually fires.
    import chat_loop
    from providers import get_provider

    snapshot = chat_loop._active_session.get()
    if snapshot is None:
        sub = chat_loop.Session()
        sub.append_user(query)
    else:
        # Canonical history: the cloud provider serialises it itself, tool
        # rounds from the local model included.
        sub = snapshot.snapshot()
        if sub.history and isinstance(sub.history[-1], UserMessage | ToolResultMessage):
            # The snapshot is taken before each local provider call, so it
            # already ends with the user's message (or this turn's tool
            # results). Another user turn would repeat the question; carry the
            # local model's restatement and reason in the system prompt.
            sub.system = (
                f"{sub.system}\n\n{_ESCALATION_NOTE.format(reason=reason, query=query)}"
            )
        else:
            sub.append_user(f"[escalation: {reason}] {query}")

    # Older tool results are capped on the way out; the latest round (the
    # one that likely prompted the escalation) is forwarded whole.
    big = chat_loop.cap_escalation_provider(
        get_provider(cfg.escalation_provider, model_override=cfg.escalation_model),
        len(sub.history),
    )
    log.info(
        "escalate_to_big_model -> %s:%s (snapshot=%s, %d messages)",
        cfg.escalation_provider,
        cfg.escalation_model,
        snapshot is not None,
        len(sub.history),
    )
    reply = chat_loop._chat_with_provider(
        big, sub, exclude_tools={"escalate_to_big_model"}
    )
    log.info("escalate_to_big_model done reply=%d chars", len(reply))
    return {
        "status": "ok",
        "model": f"{cfg.escalation_provider}:{cfg.escalation_model}",
        "reason": reason,
        "reply": reply,
    }
