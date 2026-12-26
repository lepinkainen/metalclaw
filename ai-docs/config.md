# config

`config.py` — pydantic v2 `BaseModel` with `frozen=True`, `extra="ignore"`.

## Search order

1. `$METALCLAW_CONFIG` env var (absolute path).
2. `./config.yaml` in cwd (dev convenience; gitignored).
3. `$XDG_CONFIG_HOME/metalclaw/config.yaml` or `~/.config/metalclaw/config.yaml`.

`get_config()` is `@lru_cache(maxsize=1)`. Tests must call `config.reset_cache()` after mutating env (`tests/conftest.py:24`).

## Fields

| Field | Type | Default | Notes |
|---|---|---|---|
| `vault_path` | `Path` | **required** | Expanded via `expanduser()`. |
| `memory_subdir` | `str` | `"Metalclaw/Memory"` | Joined to `vault_path` for `memory_dir` property. |
| `persona` | `str?` | None | Replaces the opening "You are Metalclaw, a helpful assistant." (`chat_loop._base_prompt`). |
| `reply_language` | `str?` | None | Language in the always-reply-in rule; None = English. |
| `home_location` | `str?` | None | Added to the prompt as the default place; enables weather in the brief pipeline. |
| `family` | `tuple[FamilyMember, ...]` | `()` | `{name, birthday?, telegram_id?}`, `extra="forbid"`. Listed in the prompt; birthdays used by the brief; `telegram_id` maps group senders to names. |
| `allowed_tools` | `tuple[str, ...]?` | None | Registry names this instance may use. None = all, `[]` = none. Enforced by `registry.get_tool` / `available_tools` and `commands.is_command_allowed`. Unknown names warn at startup. |
| `calendars` | `tuple[CalendarFeed, ...]` | `()` | `{name, url, holiday=False}`, `extra="forbid"`. `webcal://` → `https://`. URLs are secrets: never log or return them. Enables `list_calendar_events`. |
| `entsoe_api_key` | `str?` | None | `ENTSOE_API_KEY` env. Enables `electricity_prices`. |
| `electricity_zone` | `str` | `"10YFI-1--------U"` | ENTSO-E bidding zone (Finland). |
| `school_lunch_url` / `school_lunch_name` | `str?` / `str` | None / `"school"` | Palmia page. Enables `school_lunch`. |
| `fastmail_api_token` | `str?` | None | `FASTMAIL_API_TOKEN` env override. |
| `wilma_url` | `str?` | None | `WILMA_URL` env. e.g. `https://example.inschool.fi`. |
| `wilma_username` | `str?` | None | `WILMA_USERNAME` env. |
| `wilma_password` | `str?` | None | `WILMA_PASSWORD` env. Never logged. |
| `wilma_totp_secret` | `str?` | None | `WILMA_TOTP_SECRET` env. Base32 authenticator setup key; only if Wilma two-step login is on. |
| `telegram_bot_token` | `str?` | None | `TELEGRAM_BOT_TOKEN` env. Frontend skipped if unset. |
| `discord_bot_token` | `str?` | None | `DISCORD_BOT_TOKEN` env. Frontend skipped if unset. |
| `discord_chat_channels` | `tuple[int, ...]` | `()` | Channels with always-respond behavior. |
| `telegram_allowed_users` | `tuple[int, ...]` | `()` | Telegram user IDs allowed to message the bot. **Empty = nobody** (deny by default). Checked by `common.is_allowed_user`. |
| `discord_allowed_users` | `tuple[int, ...]` | `()` | Discord user IDs allowed to message the bot. **Empty = nobody**. Same validator as `discord_chat_channels` (`_coerce_int_tuple`). |
| `telegram_groups` | `tuple[int, ...]?` | None | Group listening, see `frontends.md`. None = groups behave like private chats; `()` = every group ignored. |
| `telegram_admin_users` | `tuple[int, ...]` | `()` | Who may run control commands. Empty = `telegram_allowed_users`. |
| `discord_heartbeat_channel` | `int?` | None | Single dest for all `discord-*` heartbeats. |
| `provider` | `"ollama"\|"litellm"` | `"ollama"` | Active LLM provider. |
| `ollama_url` | `str` | `"http://localhost:11434/api/chat"` | `OLLAMA_URL` env. |
| `model` | `str` | `"gemma4:latest"` | Ollama model. |
| `ollama_num_ctx` | `int?` | None | Sent as `options.num_ctx`. None = model default (logged once at INFO). WARNING when `prompt_eval_count >= 0.9 * num_ctx` (Ollama truncates silently). |
| `litellm_model` | `str` | `"bedrock/anthropic.claude-haiku-4-5"` | litellm-prefixed model id. |
| `aws_region` | `str?` | None | Threaded to litellm as `aws_region_name`. |
| `aws_profile` | `str?` | None | Threaded to litellm as `aws_profile_name`. |
| `litellm_prompt_caching` | `bool` | `True` | `LiteLLMProvider`: put `cache_control: ephemeral` on the system block and the last tool. Only takes effect for Claude model strings (`anthropic/…`, `bedrock/…anthropic.…`/`…claude…`); see `providers.md`. |
| `show_tool_calls` | `bool` | `True` | Live tool-call status messages (Telegram/Discord). Per-chat `/tools on\|off` overrides in memory (not persisted). |
| `message_debounce_seconds` | `float` | `1.0` | Telegram/Discord: quiet period before buffered non-command messages become ONE turn. `0` disables. Slash commands never debounced. |
| `session_idle_reset_seconds` | `int` | `3600` | `Session.load`: a persisted chat whose newest row is older than this gets an automatic `/new` (boundary row) before the turn. `0` disables. |
| `session_max_messages` | `int` | `40` | `Session.load`: replay at most this many recent live messages, cut at a `user` row so tool rounds stay intact (`history.turns_window`). `0` disables. Any trim (idle, window, char budget) sets `Session.history_trimmed` → archived-history note in the system prompt tail. |
| `session_tool_result_replay_chars` | `int` | `2000` | `Session.load`: `ToolResultMessage.content` from earlier turns longer than this is cut + marker (`_elide_tool_results`); list length unchanged, DB rows untouched, does **not** set `history_trimmed`. `0` disables. |
| `session_max_chars` | `int` | `60000` | `Session.load`, after elision: drop oldest whole turns (cut at `user` rows) until the replay fits (`_trim_to_char_budget`); newest turn always kept. Sets `history_trimmed`. `0` disables. |
| `history_retention_days` | `int` | `0` | `bot._prune_history_daily` → `history.prune_before`: deletes `turns` / `turns_fts` / legacy `messages` rows older than this, and `dated_notes` whose day passed that long ago, at startup and daily. `0` = off. |
| `max_tool_iterations` | `int` | `25` | Chat loop: max tool-call rounds per turn; then one tool-less call forces a text answer. See `chat-loop.md`. |
| `max_repeated_tool_calls` | `int` | `3` | Chat loop: identical consecutive tool-call sets at this count are refused with an `Error:` result instead of re-run. |
| `escalation_enabled` | `bool` | `False` | Gates `escalate_to_big_model` + `/big`. |
| `escalation_provider` | provider literal | `"litellm"` | |
| `escalation_model` | `str?` | None | Defaults to per-provider model in `_resolve_and_check`. |
| `escalation_tool_result_max_chars` | `int` | `2000` | `cap_escalation_provider`: tool results in the pre-escalation history older than the latest tool round are cut to this before reaching the escalation provider. Escalation's own rounds and stored history untouched. `0` disables. |
| `heartbeat_enabled` | `bool` | `True` | |
| `heartbeat_interval_seconds` | `int` | `1800` | Clamped to `>=30` in `run()`. |
| `heartbeat_active_hours` | `tuple[int,int]?` | None | `[start, end]` 24h local; wraparound supported. |
| `heartbeat_failure_backoff_max_seconds` | `int` | `3600` | Cap for the per-action retry backoff after failed runs/deliveries (`heartbeat.backoff_seconds`). |
| `heartbeat_action_timeout_seconds` | `int` | `300` | Upper bound on one action's / pipeline's run within a tick (`asyncio.wait_for` in `heartbeat._run_tick_locked`); a timeout is a normal failure (backoff). `0` disables. Model turns run in a thread that cannot be cancelled, so a timed-out turn finishes in the background with its result discarded. |
| `heartbeat_default_channel` | `str?` | None | Fallback scope (`telegram-<id>` / `discord-<id>`) when an action has no `channel`. `cli` is no longer routable. |
| `allow_self_modification` | `bool` | `False` | Opt-in gate for `/add-tool` (the only self-modification path). Enable only when the sender allowlists restrict the frontends to the operator; never in the Docker image (no `claude` CLI). |
| `vault_search_excludes` | `tuple[str, ...]` | `()` | Glob patterns relative to vault. |
| `mcp_servers` | `tuple[McpServer, ...]` | `()` | External MCP servers; see below. Names must be unique. |
| `heartbeat_pipelines` | `tuple[PipelineAction, ...]` | `()` | Scheduled watcher pipelines (`pipelines.md`). Each: `pipeline` (registry name), exactly one of `every` (int seconds or `"5m"`) / `schedule` `{days,time,timezone}`, optional `channel` (falls back to `heartbeat_default_channel`), optional `id` (default `pipeline-<name>`). `extra="forbid"`. A dict is coerced to a one-tuple. Schedule errors are logged and the entry skipped (`heartbeat.config_pipeline_actions`). |
| `mail_ignore_labels` | `tuple[str, ...]` | `()` | Fastmail mailbox names or `Parent/Child` paths (case-insensitive) dropped by the mail pipeline before the model. A bare string is coerced to a one-tuple. Unknown names warn and are ignored. |
| `mail_pipeline_max_batch` | `int` | `50` | Mails per model call in the mail pipeline; applied **after** label+ledger filtering, oldest first. |
| `mail_pipeline_instructions` | `str` | `""` | Free-text rules appended to the mail pipeline system prompt (`User's mail rules:`). |
| `brief_days_ahead` | `int` 0-14 | `2` | Days after today in the morning brief (weather is capped at 9 days). |
| `brief_instructions` | `str` | `""` | Appended to the brief pipeline system prompt. |

### `McpServer` (`extra="forbid"` — typo keys fail, unlike `Config`)

| Field | Type | Default | Notes |
|---|---|---|---|
| `name` | `str` | **required** | `^[a-z][a-z0-9_]{0,15}$`; tool prefix is `<name>_`. |
| `transport` | `"http"\|"stdio"` | **required** | http = streamable HTTP. |
| `url` | `str?` | None | Required for http, forbidden for stdio. |
| `headers` | `dict[str,str]` | `{}` | http only. `${VAR}` expanded from env at connect time in `mcp_client._transport` (`string.Template`; `$$` escapes); missing var → that server marked down with an error naming the var (never the value); bot carries on. Never logged; not stored in Config. |
| `command` / `args` / `env` | | | stdio only (`command` required). `env` substituted like headers; child gets the SDK's allow-listed env plus these. |
| `include` | `tuple[str,...]?` | None | Allowlist of remote tool names (recommended). Unknown names → warning. |
| `exclude` | `tuple[str,...]` | `()` | Denylist; mutually exclusive with `include`. |
| `hint` | `str?` | None | Appended to the system prompt while the server has tools registered. |
| `enabled` | `bool` | `True` | |
| `startup_timeout_seconds` | `float` | `10` | Handshake + list_tools; waits overlap across servers. |
| `call_timeout_seconds` | `float` | `60` | Per tool call; httpx2 read timeout is set to this + 5. |

## Env override map (`config.py:30`)

```python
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
```

Env wins over yaml when set + non-empty. Cloud LLM credentials (`AWS_*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, …) are **not** in this map — litellm/boto3 read them directly.

Process-level env read outside `Config`: `METALCLAW_CONFIG` (config path), `METALCLAW_LOG_LEVEL` (console log level; default `INFO` — there is no REPL/`--daemon` distinction any more, `bot._setup_logging`), `XDG_DATA_HOME` (`history.db`), `XDG_STATE_HOME` (log file), `XDG_CONFIG_HOME` (config search), `${VAR}` references inside `mcp_servers` headers/env.

## Validators

- `_expand_vault_path` — `Path(str(v)).expanduser()`.
- `_coerce_chat_channels` — accepts list/tuple of int-coercible values.
- `_coerce_heartbeat_channel` — int or null.
- `_coerce_excludes` — tuple of strings.
- `_coerce_active_hours` — pair → `(int, int)`.
- `_resolve_and_check` (model-level):
  - `escalation_model = None` → fill with the per-provider default (`model` for ollama, `litellm_model` for litellm).
  - No api-key checks: cloud credentials live outside metalclaw's config.
  - `mcp_servers` names unique.
- `McpServer._check_transport` (url/command per transport; include xor exclude).

## Path helpers

- `cfg.memory_dir → vault_path / memory_subdir` (property).
- `xdg_data_dir() → $XDG_DATA_HOME/metalclaw` (or `~/.local/share/metalclaw`); creates it.

## Adding a field

1. Add to `Config` with default + type.
2. Add validator if non-trivial coercion.
3. Add `_ENV_OVERRIDES` entry if env-overridable.
4. Update `config.example.yaml`.
5. Update `_resolve_and_check` if cross-field invariant needed.
6. Add test in `tests/test_config.py`.

## Failure modes

- Missing `vault_path` → `ValueError(f"vault_path missing from {path}. ...")`.
- `extra="ignore"` swallows typos silently — careful when adding fields. Tests should assert defaults aren't accidentally renamed.
- Bedrock model strings without AWS creds in the boto3 chain fail at first `litellm.completion()` call, not at config load — no eager validation.
