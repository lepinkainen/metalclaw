"""Model-facing heartbeat-action management tools."""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, Field

import chat_loop
import heartbeat
from config import get_config
from registry import tool

log = logging.getLogger(__name__)


class _CronScheduleArgs(BaseModel):
    days: list[str] = Field(
        description=(
            "Weekdays the action fires on, three-letter abbreviations: "
            "'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'."
        )
    )
    time: str = Field(description="Local fire time as 'HH:MM' (24h).")
    timezone: str = Field(description="IANA timezone, e.g. 'Europe/Helsinki', 'UTC'.")


class _CreateHeartbeatActionArgs(BaseModel):
    kind: Literal["at", "cron", "every"] = Field(
        description=(
            "Action kind. 'at' = one-shot at a single timestamp; 'cron' = "
            "calendar-recurring on selected weekdays at one local time; "
            "'every' = interval-recurring on a fixed cadence."
        )
    )
    prompt: str = Field(
        description=(
            "Prompt run on each fire. The model receives this in heartbeat "
            "mode and is expected to either reply HEARTBEAT_OK (no alert) "
            "or with a concise alert the user should see."
        )
    )
    at: str | None = Field(
        default=None,
        description=(
            "Required when kind='at'. ISO-8601 timestamp, preferably with the "
            "UTC offset shown in the current-time line of your instructions "
            "(e.g. '2026-05-08T15:30:00+03:00'). Tz-naive values are treated "
            "as the user's local time."
        ),
    )
    schedule: _CronScheduleArgs | None = Field(
        default=None,
        description="Required when kind='cron'.",
    )
    every: int | None = Field(
        default=None,
        description="Required when kind='every'. Cadence in seconds (>0).",
    )
    channel: str | None = Field(
        default=None,
        description=(
            "Optional channel address for notifications, e.g. "
            "'telegram-123456', 'discord-987654'. Defaults to the active "
            "frontend scope, then config.heartbeat_default_channel."
        ),
    )


def _visible() -> frozenset[str] | None:
    return get_config().visible_scopes(chat_loop.current_scope.get())


def _resolve_channel(explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    scope = chat_loop.current_scope.get()
    if scope:
        return scope
    cfg = get_config()
    if cfg.heartbeat_default_channel:
        return cfg.heartbeat_default_channel
    raise ValueError(
        "no channel resolvable — pass channel=... or set "
        "heartbeat_default_channel in config.yaml"
    )


@tool(
    description=(
        "Schedule a proactive heartbeat action. Use 'at' for one-shot "
        "reminders at a specific timestamp, 'cron' for calendar-based "
        "recurring checks (e.g. weekday mornings), 'every' for interval-"
        "based watches (e.g. every 30 minutes). The action is stored in "
        "the bot-owned ledger and runs on the heartbeat scheduler."
    ),
    args=_CreateHeartbeatActionArgs,
)
def create_heartbeat_action(
    kind: str,
    prompt: str,
    at: str | None = None,
    schedule: dict[str, Any] | None = None,
    every: int | None = None,
    channel: str | None = None,
) -> dict[str, Any]:
    log.info(
        "create_heartbeat_action kind=%s channel=%r at=%r every=%r schedule=%s prompt=%.200s",
        kind,
        channel,
        at,
        every,
        schedule,
        prompt,
    )
    try:
        action_kind = heartbeat.ActionKind(kind)
    except ValueError as e:
        log.warning("create_heartbeat_action invalid kind: %s", e)
        return {"error": "invalid_kind", "message": str(e)}

    cron: heartbeat.CronSchedule | None = None
    if action_kind == heartbeat.ActionKind.CRON:
        if not schedule:
            log.warning("create_heartbeat_action cron without schedule")
            return {
                "error": "missing_schedule",
                "message": "kind=cron requires schedule",
            }
        try:
            cron = heartbeat.CronSchedule(
                days=heartbeat.normalise_weekdays(schedule.get("days") or []),
                time=heartbeat.validate_time_string(str(schedule.get("time", ""))),
                timezone=heartbeat.validate_timezone(str(schedule.get("timezone", ""))),
            )
        except ValueError as e:
            log.warning("create_heartbeat_action invalid schedule: %s", e)
            return {"error": "invalid_schedule", "message": str(e)}

    try:
        resolved_channel = _resolve_channel(channel)
    except ValueError as e:
        log.warning("create_heartbeat_action no channel: %s", e)
        return {"error": "no_channel", "message": str(e)}

    scope = chat_loop.current_scope.get()
    visible = _visible()
    if visible is not None and resolved_channel not in visible:
        log.warning("create_heartbeat_action: channel %s refused", resolved_channel)
        return {
            "error": "channel_not_allowed",
            "message": "Reminders can only be sent to this chat; leave channel out.",
        }
    try:
        action = heartbeat.create_action(
            kind=action_kind,
            prompt=prompt,
            channel=resolved_channel,
            created_from=scope,
            at=at,
            schedule=cron,
            every=every,
        )
    except ValueError as e:
        log.warning("create_heartbeat_action rejected: %s", e)
        return {"error": "invalid_arguments", "message": str(e)}
    log.info(
        "create_heartbeat_action created id=%s channel=%s", action.id, resolved_channel
    )
    return {"status": "created", "action": action.to_dict()}


class _ListHeartbeatActionsArgs(BaseModel):
    include_completed: bool = Field(
        default=False,
        description="Include actions that have already completed (one-shots that fired).",
    )


@tool(
    description=(
        "List the user's currently scheduled heartbeat actions. Pass "
        "include_completed=true to also see archived one-shots."
    ),
    args=_ListHeartbeatActionsArgs,
    parallel_safe=True,
)
def list_heartbeat_actions(include_completed: bool = False) -> dict[str, Any]:
    ledger = heartbeat.load_ledger()
    log.info(
        "list_heartbeat_actions active=%d completed=%d include_completed=%s",
        len(ledger.actions),
        len(ledger.completed),
        include_completed,
    )
    visible = _visible()

    def _shown(channel: str | None) -> bool:
        return visible is None or channel in visible

    out: dict[str, Any] = {
        "active": [a.to_dict() for a in ledger.actions if _shown(a.channel)]
    }
    if include_completed:
        out["completed"] = [c for c in ledger.completed if _shown(c.get("channel"))]
    return out


class _CancelHeartbeatActionArgs(BaseModel):
    action_id: str = Field(
        description="Six-character action id (from list_heartbeat_actions)."
    )


@tool(
    description=(
        "Cancel a scheduled heartbeat action by id. Returns status='cancelled' "
        "with the removed action, or status='not_found' if the id does not match."
    ),
    args=_CancelHeartbeatActionArgs,
)
def cancel_heartbeat_action(action_id: str) -> dict[str, Any]:
    action_id = action_id.strip()
    visible = _visible()
    if visible is not None and not any(
        a.id == action_id and a.channel in visible
        for a in heartbeat.load_ledger().actions
    ):
        return {"status": "not_found", "action_id": action_id}
    removed = heartbeat.cancel(action_id)
    log.info("cancel_heartbeat_action id=%r found=%s", action_id, removed is not None)
    if removed is None:
        return {"status": "not_found", "action_id": action_id}
    return {"status": "cancelled", "action": removed.to_dict()}
