"""Metalclaw entrypoint.

Wires the Telegram and Discord frontends together with the heartbeat
scheduler and runs headless until interrupted. Imports ``tools`` to trigger ``@tool`` registrations before any
provider is invoked.
"""

import argparse
import asyncio
import logging
import logging.handlers
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import discord
from telegram.ext import Application

import heartbeat
import history
import mcp_client
import memory
import registry
from config import get_config
from frontends import common as _common
from frontends import telegram as _telegram
from frontends.discord import (
    start_discord as _start_discord,
)
from frontends.discord import (
    stop_discord as _stop_discord,
)
from frontends.telegram import (
    start_telegram as _start_telegram,
)
from frontends.telegram import (
    stop_telegram as _stop_telegram,
)

log = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class _NoTraceback(logging.Formatter):
    """Console formatter: one-line errors; full tracebacks go to the log file only."""

    def formatException(self, ei) -> str:
        return ""


def _log_file_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "metalclaw" / "metalclaw.log"


def _setup_logging() -> Path:
    """DEBUG rotating file log (always) + INFO console handler.

    Console level can be overridden with METALCLAW_LOG_LEVEL. Returns the log path.
    """
    path = _log_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(_LOG_FORMAT)
    file_h = logging.handlers.RotatingFileHandler(
        path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_h.setLevel(logging.DEBUG)
    file_h.setFormatter(fmt)
    console_level = os.environ.get("METALCLAW_LOG_LEVEL", "").upper() or "INFO"
    console_h = logging.StreamHandler()
    console_h.setLevel(getattr(logging, console_level, logging.INFO))
    console_h.setFormatter(_NoTraceback(_LOG_FORMAT))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.DEBUG)
    root.addHandler(file_h)
    root.addHandler(console_h)
    root.addHandler(_common.recent_warnings)  # feeds /status
    for name in (
        "httpx",
        "httpcore",
        "telegram",
        "discord",
        "litellm",
        "LiteLLM",
        "asyncio",
        "markdown_it",
    ):
        logging.getLogger(name).setLevel(logging.WARNING)
    return path


def _log_startup(cfg, args: argparse.Namespace, log_path: Path) -> None:
    from config import _config_path

    log.info("startup: pid=%d log_file=%s", os.getpid(), log_path)
    log.info("startup: config=%s", _config_path())
    log.info(
        "startup: provider=%s model=%s",
        cfg.provider,
        cfg.model if cfg.provider == "ollama" else cfg.litellm_model,
    )
    log.info(
        "startup: escalation enabled=%s provider=%s model=%s",
        cfg.escalation_enabled,
        cfg.escalation_provider,
        cfg.escalation_model,
    )
    log.info(
        "startup: heartbeat enabled=%s interval=%s active_hours=%s",
        cfg.heartbeat_enabled,
        cfg.heartbeat_interval_seconds,
        cfg.heartbeat_active_hours,
    )
    log.info(
        "startup: frontends telegram=%s discord=%s",
        (not args.no_telegram) and bool(cfg.telegram_bot_token),
        (not args.no_discord) and bool(cfg.discord_bot_token),
    )
    log.info(
        "startup: mcp servers=%s enabled=%s",
        [s.name for s in cfg.mcp_servers],
        [s.name for s in cfg.mcp_servers if s.enabled],
    )


async def _prune_history_daily(days: int) -> None:
    """Apply ``history_retention_days`` at startup and then once a day."""
    while True:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        try:
            removed = await asyncio.to_thread(history.prune_before, cutoff)
            log.info("history: removed %d row(s) older than %d days", removed, days)
        except Exception:
            log.exception("history: retention run failed")
        await asyncio.sleep(24 * 3600)


async def _async_main(*, with_telegram: bool, with_discord: bool) -> None:
    import tools  # noqa: F401 — triggers @tool registrations

    cfg = get_config()
    migrated = memory.migrate_legacy_scopes()
    if migrated:
        log.info(
            "memory: migrated %d legacy scope file(s) into memory.md (%s); originals renamed to *.bak",
            len(migrated),
            ", ".join(migrated),
        )
    # Before any frontend starts so the first turn already sees MCP tools.
    await asyncio.to_thread(mcp_client.start, cfg.mcp_servers)
    unknown = sorted(set(cfg.allowed_tools or ()) - set(registry.TOOLS))
    if unknown:
        log.warning("allowed_tools: no such tool: %s", ", ".join(unknown))
    tg_app: Application | None = None
    if with_telegram:
        if not cfg.telegram_bot_token:
            if not (with_discord and cfg.discord_bot_token):
                raise RuntimeError(
                    "telegram_bot_token missing — set TELEGRAM_BOT_TOKEN env or "
                    "telegram_bot_token in config.yaml"
                )
            log.info("telegram: no telegram_bot_token — disabled")
        else:
            if not cfg.telegram_allowed_users and not cfg.telegram_groups:
                log.warning(
                    "telegram: telegram_allowed_users is empty, "
                    "every message will be ignored"
                )
            tg_app = await _start_telegram(cfg.telegram_bot_token)
            log.info(
                "telegram polling started (%d known chat(s))",
                _telegram.known_chat_count(),
            )

    discord_client: discord.Client | None = None
    discord_task: asyncio.Task | None = None
    if with_discord:
        if not cfg.discord_bot_token:
            if tg_app is None:
                raise RuntimeError(
                    "no frontend token configured — set telegram_bot_token or "
                    "discord_bot_token"
                )
            log.info("discord: no discord_bot_token — disabled")
        else:
            if not cfg.discord_allowed_users:
                log.warning(
                    "discord: discord_allowed_users is empty, "
                    "every message will be ignored"
                )
            discord_client, discord_task = await _start_discord(cfg.discord_bot_token)
            log.info("discord: gateway connecting…")

    stop = asyncio.Event()
    hb_task = asyncio.create_task(heartbeat.run(stop))
    retention_task = (
        asyncio.create_task(_prune_history_daily(cfg.history_retention_days))
        if cfg.history_retention_days
        else None
    )

    try:
        log.info("running — Ctrl-C to exit")
        try:
            await asyncio.Event().wait()
        except KeyboardInterrupt, asyncio.CancelledError:
            pass
    finally:
        stop.set()
        if retention_task is not None:
            retention_task.cancel()
        try:
            await asyncio.wait_for(hb_task, timeout=5)
        except TimeoutError, asyncio.CancelledError:
            hb_task.cancel()
        await asyncio.to_thread(mcp_client.stop)
        if tg_app is not None:
            await _stop_telegram(tg_app)
        if discord_client is not None and discord_task is not None:
            await _stop_discord(discord_client, discord_task)


def main() -> None:
    parser = argparse.ArgumentParser(prog="metalclaw")
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="skip starting the Telegram frontend",
    )
    parser.add_argument(
        "--no-discord",
        action="store_true",
        help="skip starting the Discord frontend",
    )
    args = parser.parse_args()

    log_path = _setup_logging()

    try:
        _log_startup(get_config(), args, log_path)
    except Exception:
        log.exception("startup summary failed")

    try:
        asyncio.run(
            _async_main(
                with_telegram=not args.no_telegram,
                with_discord=not args.no_discord,
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
