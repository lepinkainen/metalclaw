"""Tool implementations split by domain.

Importing this package triggers ``@tool`` registration side-effects in every
submodule. ``bot.py`` does ``import tools`` at runtime in ``_async_main()`` to
populate the global ``registry.TOOLS`` dict before any provider runs.
"""

from .calendars import list_calendar_events
from .conversation_history import search_conversation_history
from .dated_notes import add_dated_note, list_dated_notes, remove_dated_note
from .dice import roll_die
from .electricity import electricity_prices
from .escalation import escalate_to_big_model
from .heartbeat_tools import (
    cancel_heartbeat_action,
    create_heartbeat_action,
    list_heartbeat_actions,
)
from .inbox import append_to_inbox
from .mail import (
    add_email_label,
    check_new_mail,
    list_email_labels,
    list_emails,
    mark_emails_reported,
    read_email,
    remove_email_label,
)
from .manual import read_manual
from .memory_tools import (
    add_user_fact,
    add_user_instruction,
    forget_user_memory,
    get_user_memory,
    set_user_preference,
)
from .school_lunch import school_lunch
from .search import read_note, search_vault
from .system_info import system_info
from .trains import train_departures
from .weather import weather
from .wilma import (
    find_wilma_message,
    list_wilma_messages,
    list_wilma_news,
    read_wilma_message,
    read_wilma_news,
)

__all__ = [
    "add_dated_note",
    "add_email_label",
    "add_user_fact",
    "add_user_instruction",
    "append_to_inbox",
    "cancel_heartbeat_action",
    "check_new_mail",
    "create_heartbeat_action",
    "electricity_prices",
    "escalate_to_big_model",
    "find_wilma_message",
    "forget_user_memory",
    "get_user_memory",
    "list_calendar_events",
    "list_dated_notes",
    "list_email_labels",
    "list_emails",
    "list_heartbeat_actions",
    "list_wilma_messages",
    "list_wilma_news",
    "mark_emails_reported",
    "read_email",
    "read_manual",
    "read_note",
    "read_wilma_message",
    "read_wilma_news",
    "remove_dated_note",
    "remove_email_label",
    "roll_die",
    "school_lunch",
    "search_conversation_history",
    "search_vault",
    "set_user_preference",
    "system_info",
    "train_departures",
    "weather",
]
