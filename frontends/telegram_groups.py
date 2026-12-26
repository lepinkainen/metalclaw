"""Group listening for Telegram (``telegram_groups``): pure helpers, no I/O.

In a listed group the bot stores every message as background and answers only
when it is tagged or someone replies to one of its messages.
"""

from typing import Any

from telegram import MessageEntity, Update

from config import get_config

_GROUP_TYPES = frozenset({"group", "supergroup"})
_QUOTE_LIMIT = 500


def is_listening_group(update: Update) -> bool:
    """True for any group chat once ``telegram_groups`` is set.

    Membership in the list is a separate question (``is_listed``): with the
    setting in use, an unlisted group must be ignored, not treated as private.
    """
    chat_type = getattr(update.effective_chat, "type", None)
    return get_config().telegram_groups is not None and chat_type in _GROUP_TYPES


def is_listed(chat_id: int) -> bool:
    return chat_id in (get_config().telegram_groups or ())


def sender_name(user: Any) -> str:
    """Configured family name, else the Telegram first name, on one line."""
    for member in get_config().family:
        if member.telegram_id is not None and member.telegram_id == user.id:
            return member.name
    raw = getattr(user, "first_name", None) or getattr(user, "username", None)
    # The name is a "Name: text" prefix, so a colon in it would be ambiguous.
    return " ".join(str(raw or "Someone").replace(":", " ").split())


def _bot_mentions(message: Any, bot: Any) -> list[str]:
    """Texts in ``message`` that tag the bot."""
    found = message.parse_entities([MessageEntity.MENTION, MessageEntity.TEXT_MENTION])
    handle = f"@{bot.username}".lower()
    return [
        text
        for entity, text in found.items()
        if text.lower() == handle
        or (entity.user is not None and entity.user.id == bot.id)
    ]


def is_addressed(message: Any, bot: Any) -> bool:
    """True when ``message`` tags the bot or replies to one of its messages."""
    replied = message.reply_to_message
    author = getattr(replied, "from_user", None)
    if author is not None and author.id == bot.id:
        return True
    return bool(_bot_mentions(message, bot))


def strip_mentions(message: Any, bot: Any) -> str:
    text = message.text
    for mention in _bot_mentions(message, bot):
        text = text.replace(mention, "", 1)
    return text.strip(" ,:")


def with_quote(message: Any, bot: Any, text: str) -> str:
    """``text`` preceded by the message it replies to, which may be old enough
    to have left the replayed history."""
    text = text or "(tagged you without adding a question)"
    replied = message.reply_to_message
    quoted = getattr(replied, "text", None)
    if not quoted:
        return text
    author = getattr(replied, "from_user", None)
    if author is None:
        who = "someone"
    else:
        who = "you" if author.id == bot.id else sender_name(author)
    if len(quoted) > _QUOTE_LIMIT:
        quoted = quoted[:_QUOTE_LIMIT] + "…"
    return f"[replying to {who}: {quoted}]\n{text}"
