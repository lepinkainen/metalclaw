import logging
import os
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

log = logging.getLogger(__name__)


def _config_path() -> Path:
    """Search order: METALCLAW_CONFIG env, ./config.yaml in cwd, then XDG default."""
    override = os.environ.get("METALCLAW_CONFIG")
    if override:
        return Path(override).expanduser()
    cwd_path = Path.cwd() / "config.yaml"
    if cwd_path.exists():
        return cwd_path
    xdg = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(xdg) / "metalclaw" / "config.yaml"


def xdg_data_dir() -> Path:
    """Return ``$XDG_DATA_HOME/metalclaw`` (or ``~/.local/share/metalclaw``), creating it."""
    xdg = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    p = Path(xdg) / "metalclaw"
    p.mkdir(parents=True, exist_ok=True)
    return p


_ENV_OVERRIDES = {
    "FASTMAIL_API_TOKEN": "fastmail_api_token",
    "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
    "DISCORD_BOT_TOKEN": "discord_bot_token",
    "OLLAMA_URL": "ollama_url",
    "WILMA_URL": "wilma_url",
    "WILMA_USERNAME": "wilma_username",
    "WILMA_PASSWORD": "wilma_password",
    "WILMA_TOTP_SECRET": "wilma_totp_secret",
    "ENTSOE_API_KEY": "entsoe_api_key",
}

Provider = Literal["ollama", "litellm"]

_MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")


class McpServer(BaseModel):
    """One ``mcp_servers:`` entry. ``extra="forbid"`` so key typos fail loudly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    transport: Literal["stdio", "http"]
    url: str | None = None
    headers: dict[str, str] = {}
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = {}
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()
    hint: str | None = None
    enabled: bool = True
    startup_timeout_seconds: float = 10
    call_timeout_seconds: float = 60

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _MCP_NAME_RE.match(v):
            raise ValueError(
                f"mcp_servers name {v!r} must match {_MCP_NAME_RE.pattern}"
            )
        return v

    @model_validator(mode="after")
    def _check_transport(self) -> McpServer:
        if self.transport == "http" and (not self.url or self.command):
            raise ValueError(f"mcp_servers[{self.name}]: http needs url, not command")
        if self.transport == "stdio" and (not self.command or self.url):
            raise ValueError(f"mcp_servers[{self.name}]: stdio needs command, not url")
        if self.include is not None and self.exclude:
            raise ValueError(
                f"mcp_servers[{self.name}]: include and exclude are mutually exclusive"
            )
        return self


class PipelineAction(BaseModel):
    """One scheduled watcher pipeline from ``heartbeat_pipelines``.

    Same schedule vocabulary as a model-prompt heartbeat action: exactly one
    of ``every`` (seconds or ``5m``-style) or ``schedule`` (``days`` / ``time``
    / ``timezone``). ``channel`` defaults to ``heartbeat_default_channel``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    pipeline: str
    every: int | str | None = None
    schedule: dict[str, Any] | None = None
    channel: str | None = None
    id: str | None = None


class FamilyMember(BaseModel):
    """One ``family:`` entry. ``telegram_id`` maps group messages to ``name``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    birthday: date | None = None
    telegram_id: int | None = None


class CalendarFeed(BaseModel):
    """One ``calendars:`` entry: a published iCal feed.

    The URL usually contains a secret, so it must never be logged or returned.
    ``holiday`` marks a public-holiday calendar.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    url: str
    holiday: bool = False

    @field_validator("url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if v.startswith("webcal://"):
            v = "https://" + v.removeprefix("webcal://")
        if not v.startswith(("https://", "http://")):
            raise ValueError("calendar url must start with https:// or webcal://")
        return v


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    vault_path: Path
    memory_subdir: str = "Metalclaw/Memory"
    # Instance identity. Unset keeps the built-in Metalclaw prompt.
    persona: str | None = None
    reply_language: str | None = None
    home_location: str | None = None
    family: tuple[FamilyMember, ...] = ()
    # Tools the model and slash commands may use, by registry name (MCP tools
    # included). None means all; an empty list means none.
    allowed_tools: tuple[str, ...] | None = None
    # Data sources. Each tool is offered only when its setting is present.
    calendars: tuple[CalendarFeed, ...] = ()
    entsoe_api_key: str | None = None
    electricity_zone: str = "10YFI-1--------U"
    school_lunch_url: str | None = None
    school_lunch_name: str = "school"
    fastmail_api_token: str | None = None
    wilma_url: str | None = None
    wilma_username: str | None = None
    wilma_password: str | None = None
    wilma_totp_secret: str | None = None
    telegram_bot_token: str | None = None
    discord_bot_token: str | None = None
    discord_chat_channels: tuple[int, ...] = ()
    # Sender allowlists; empty means nobody may use that frontend.
    telegram_allowed_users: tuple[int, ...] = ()
    discord_allowed_users: tuple[int, ...] = ()
    # Group listening. None: groups work like private chats (allowed senders
    # get an answer to every message). Set: the bot reads along in exactly
    # these groups, answers any member who tags it, and ignores other groups.
    telegram_groups: tuple[int, ...] | None = None
    # Who may use control commands (/new, /status, ...). Empty: allowed senders.
    telegram_admin_users: tuple[int, ...] = ()
    discord_heartbeat_channel: int | None = None
    ollama_url: str = "http://localhost:11434/api/chat"
    model: str = "gemma4:latest"
    ollama_temperature: float | None = None
    ollama_top_p: float | None = None
    ollama_top_k: int | None = None
    # Ollama context window (tokens). None keeps the model's own default.
    ollama_num_ctx: int | None = None
    provider: Provider = "ollama"
    litellm_model: str = "bedrock/anthropic.claude-haiku-4-5"
    aws_region: str | None = None
    aws_profile: str | None = None
    litellm_prompt_caching: bool = True
    escalation_enabled: bool = False
    escalation_provider: Provider = "litellm"
    escalation_model: str | None = None
    # Older tool results forwarded to an escalation are cut to this many
    # chars; the latest tool round stays whole. 0 disables.
    escalation_tool_result_max_chars: int = 2000
    heartbeat_enabled: bool = True
    heartbeat_interval_seconds: int = 1800
    heartbeat_active_hours: tuple[int, int] | None = None
    heartbeat_default_channel: str | None = None
    heartbeat_failure_backoff_max_seconds: int = 3600
    # Upper bound on one action's run within a tick. 0 disables.
    heartbeat_action_timeout_seconds: int = 300
    vault_search_excludes: tuple[str, ...] = ()
    allow_self_modification: bool = False
    show_tool_calls: bool = True
    message_debounce_seconds: float = 1.0
    max_tool_iterations: int = 25
    max_repeated_tool_calls: int = 3
    # Conversation trimming (see chat_loop.Session.load). 0 disables each.
    session_idle_reset_seconds: int = 3600
    session_max_messages: int = 40
    # Replayed tool results from earlier turns are cut to this many chars.
    session_tool_result_replay_chars: int = 2000
    # Oldest whole turns are dropped until the replay fits this many chars.
    session_max_chars: int = 60000
    # Delete stored conversations older than this many days. 0 keeps everything.
    history_retention_days: int = Field(default=0, ge=0)
    mcp_servers: tuple[McpServer, ...] = ()
    # Watcher pipelines (ai-docs/mail-pipeline-plan.md): Fastmail labels whose
    # mail the code-first mail check drops before the model sees anything, the
    # cap on mails per model call, and the scheduled pipeline actions.
    mail_ignore_labels: tuple[str, ...] = ()
    mail_pipeline_max_batch: int = 50
    mail_pipeline_instructions: str = ""
    # Morning brief pipeline: days after today to cover, and extra rules.
    brief_days_ahead: int = Field(default=2, ge=0, le=14)
    brief_instructions: str = ""
    heartbeat_pipelines: tuple[PipelineAction, ...] = ()

    def visible_scopes(self, scope: str | None) -> frozenset[str] | None:
        """Chats whose history and reminders ``scope`` may see; None = all.

        With group listening on, several people talk to the bot, so nothing
        from a private chat may surface in a group, or in a scheduled run
        (scope None), which may post there. A private chat sees itself and
        the groups.
        """
        if self.telegram_groups is None:
            return None
        groups = {f"telegram-{chat_id}" for chat_id in self.telegram_groups}
        return frozenset(groups | ({scope} if scope else set()))

    @property
    def memory_dir(self) -> Path:
        return self.vault_path / self.memory_subdir

    @field_validator("vault_path", mode="before")
    @classmethod
    def _expand_vault_path(cls, v: Any) -> Path:
        return Path(str(v)).expanduser()

    @field_validator("mail_ignore_labels", mode="before")
    @classmethod
    def _coerce_ignore_labels(cls, v: Any) -> tuple[str, ...]:
        if v is None:
            return ()
        if isinstance(v, str):
            return (v,)
        return tuple(str(x) for x in v)

    @field_validator("heartbeat_pipelines", mode="before")
    @classmethod
    def _coerce_pipelines(cls, v: Any) -> tuple[Any, ...]:
        if v is None:
            return ()
        if isinstance(v, dict):
            return (v,)
        return tuple(v)

    @field_validator(
        "discord_chat_channels",
        "telegram_allowed_users",
        "telegram_admin_users",
        "discord_allowed_users",
        mode="before",
    )
    @classmethod
    def _coerce_int_tuple(cls, v: Any, info: ValidationInfo) -> tuple[int, ...]:
        what = "channel" if info.field_name == "discord_chat_channels" else "user"
        msg = f"{info.field_name} must be a list of integer {what} IDs"
        if v is None:
            return ()
        if isinstance(v, str) or not isinstance(v, (list, tuple)):
            raise ValueError(msg)  # noqa: TRY004 pydantic validator
        try:
            return tuple(int(c) for c in v)
        except (TypeError, ValueError) as e:
            raise ValueError(msg) from e

    @field_validator("telegram_groups", mode="before")
    @classmethod
    def _coerce_groups(cls, v: Any) -> tuple[int, ...] | None:
        if v is None:
            return None
        if not isinstance(v, (list, tuple)):
            raise ValueError("telegram_groups must be a list of integer chat IDs")  # noqa: TRY004 pydantic validator
        try:
            return tuple(int(c) for c in v)
        except (TypeError, ValueError) as e:
            raise ValueError(
                "telegram_groups must be a list of integer chat IDs"
            ) from e

    @field_validator("discord_heartbeat_channel", mode="before")
    @classmethod
    def _coerce_heartbeat_channel(cls, v: Any) -> int | None:
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError) as e:
            raise ValueError(
                "discord_heartbeat_channel must be an integer channel ID"
            ) from e

    @field_validator("vault_search_excludes", mode="before")
    @classmethod
    def _coerce_excludes(cls, v: Any) -> tuple[str, ...]:
        if v is None:
            return ()
        if isinstance(v, str) or not isinstance(v, (list, tuple)):
            raise ValueError("vault_search_excludes must be a list of glob patterns")  # noqa: TRY004 pydantic validator
        return tuple(str(e) for e in v)

    @field_validator("heartbeat_active_hours", mode="before")
    @classmethod
    def _coerce_active_hours(cls, v: Any) -> tuple[int, int] | None:
        if v is None:
            return None
        if not (isinstance(v, (list, tuple)) and len(v) == 2):
            raise ValueError(
                "heartbeat_active_hours must be a [start_hour, end_hour] pair or null"
            )
        return (int(v[0]), int(v[1]))

    @model_validator(mode="after")
    def _resolve_and_check(self) -> Config:
        names = [s.name for s in self.mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError(f"mcp_servers: duplicate names in {names}")
        provider_models = {
            "ollama": self.model,
            "litellm": self.litellm_model,
        }
        if self.escalation_model is None:
            return self.model_copy(
                update={"escalation_model": provider_models[self.escalation_provider]}
            )
        return self


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level YAML must be a mapping")  # noqa: TRY004 callers catch ValueError
    return data


def _merge_env(raw: dict[str, Any]) -> None:
    for env_name, key in _ENV_OVERRIDES.items():
        value = os.environ.get(env_name)
        if value:
            raw[key] = value
            log.info("config: env override applied %s -> %s", env_name, key)


@lru_cache(maxsize=1)
def get_config() -> Config:
    path = _config_path()
    raw = _load_yaml(path)
    log.info(
        "config: loading %s (exists=%s, %d yaml keys)", path, path.exists(), len(raw)
    )
    if not raw.get("vault_path"):
        raise ValueError(
            f"vault_path missing from {path}. "
            "Copy config.example.yaml to that location and edit."
        )
    _merge_env(raw)
    try:
        cfg = Config.model_validate(raw)
    except ValidationError as e:
        log.error("config: validation failed for %s", path)
        raise ValueError(str(e)) from e
    log.debug("config: loaded keys=%s", sorted(raw))
    return cfg


def reset_cache() -> None:
    """Clear cached config — used by tests after mutating env."""
    get_config.cache_clear()
