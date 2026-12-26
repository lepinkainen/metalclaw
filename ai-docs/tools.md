# tools

## Registration

`@tool(description=..., args=PydanticModel | None, parallel_safe=False)` decorator (`registry.py`):
1. `args=None` → `_EMPTY_PARAMETERS` (zero-arg).
2. Else `_schema_from_model(args)` inlines every `$ref` into the referencing node (`_inline_refs`, so nested pydantic models become self-contained `object` specs — no `$defs`), then recursively (`_clean_spec`) strips `title`, collapses `Optional` `anyOf` to a single non-null type, and drops `default: None` keys.
3. Stores `Tool(func, schema={"type":"function","function":{"name","description","parameters"}}, args_model, parallel_safe)` in `TOOLS[func.__name__]`.

### Availability (`registry.get_tool` / `available_tools`)

`TOOLS` is everything registered; never offer or run a tool from it directly. `get_tool(name)` returns it only if `allowed_tools` permits it and its `configured=lambda cfg: ...` predicate (optional `@tool` argument) is true. `available_tools()` is the filtered dict. Users: chat loop, `/`-tool commands, `read_manual`. Built-in commands that mirror a tool carry `CommandSpec.tool` and are checked by `commands.is_command_allowed`. Within a turn `_chat_with_provider` additionally refuses any call it did not offer (`only_tools` / `exclude_tools`).

### `parallel_safe`

Opt-in flag (default `False`, never part of the provider-facing schema). `True` means read-only with no ordering dependence: when every call in one model round is `parallel_safe`, `chat_loop._chat_with_provider` runs them concurrently (see `chat-loop.md`). Marked `True`: `weather`, `train_departures`, `list_emails`, `read_email`, `list_email_labels`, `search_vault`, `read_note`, `search_conversation_history`, `list_wilma_messages`, `read_wilma_message`, `find_wilma_message`, `list_wilma_news`, `read_wilma_news`, `get_user_memory`, `list_heartbeat_actions`, `read_manual`, `roll_die`. Everything else stays `False`: memory/heartbeat mutators, `append_to_inbox`, `add_email_label`, `remove_email_label`, `check_new_mail` (writes `_last_candidates`), `mark_emails_reported`, `escalate_to_big_model`, and all MCP tools. A parallel-safe tool must tolerate running in a `tool-N` worker thread alongside other parallel-safe tools (shared caches such as `_FM_SESSION` are idempotent fills; `wilma.get_client()` is locked).

The function `__name__` is the registry key — also what providers see as the tool name. Don't shadow.

## Schema shape (consumed by providers)

```python
{
    "type": "function",
    "function": {
        "name": "weather",
        "description": "...",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "..."},
            },
            "required": ["location"],
        },
    },
}
```

Ollama and litellm consume this directly (litellm normalises to per-backend formats internally — Anthropic's `input_schema`, etc.).

## Catalog

| Name | File:line | Args | Returns | Notes |
|---|---|---|---|---|
| `roll_die` | `tools.py:18` | `sides: int` | `str` | RNG. |
| `weather` | `tools.py:94` | `location: str, days?: 1-9, hourly=False` | `dict` | `days` adds `daily` (wind max, UV; uses the met.no `complete` endpoint), `hourly` adds `hourly_today`; without them the output is as before. Geocode via Nominatim → MET Norway forecast. Today + tomorrow summaries, bucketed by the bot's local timezone (met.no timestamps are UTC). Empty timeseries → `ValueError`. |
| `list_calendar_events` | `tools/calendars.py` | `start_date?, days=1 (≤92), calendar?, query?` | `dict` | iCal feeds from `calendars`, recurrence expanded with `recurring-ical-events`; local times, all-day `end` is the inclusive last day; 10 min in-memory cache per feed; max 100 events (`omitted_events`). One failing feed → `unavailable_calendars`; all failing → error. Rules producing >24 occurrences/day are skipped. |
| `electricity_prices` | `tools/electricity.py` | `day="today"\|"tomorrow"` | `dict` | ENTSO-E A44, c/kWh excluding VAT, averaged per hour. Omitted points repeat the previous price (forward-filled). `available: false` when not published. |
| `add_dated_note` / `list_dated_notes` / `remove_dated_note` | `tools/dated_notes.py` | `date, text, end_date?` / – / `note_id` | `dict` | Table `dated_notes`; offered only when `heartbeat_pipelines` has a `brief`. Each note belongs to the chat it was added in; `Config.visible_scopes` decides which chats and briefs show it, and `add_dated_note` returns a `warning` when no brief will. Removing only sets `removed_at`. |
| `school_lunch` | `tools/school_lunch.py` | `day?` | `dict` | Palmia HTML page, Finnish section, this + next week. |
| `train_departures` | `tools.py:175` | `station: str, line?: str, count: int=5` | `dict` | Digitraffic Finnish rail. Station metadata cached 24h (`_station_list`). Line filter fetches `_LINE_FILTER_FETCH` (100) commuter departures and filters client-side. API returns trains ordered by train number, so departures are sorted by `scheduled_time` before cutting to `count`. |
| `list_emails` | `tools.py:346` | `mailbox="inbox", unread_only=False, from_search?, limit?` | `dict` | Fastmail JMAP. `mailbox="all"` sweeps everywhere except trash/junk/drafts/sent. |
| `read_email` | `tools.py:494` | `email_id: str` | `dict` | Body + attachments. Truncates at 20000 chars. HTML→markdown via `markdownify`. |
| `check_new_mail` | `tools/mail.py` | — | `dict` | Unread-anywhere or flagged-Inbox emails (limit 50) minus the shared `reported_items` ledger in history.db (`source="mail"`; a legacy `mail_reported.sqlite3` is imported once by `migrate_legacy_ledger` and renamed `.bak`). Stores ids in `_last_candidates`. Superseded for scheduled use by the `mail` pipeline (`pipelines.md`), which never calls either tool. |
| `mark_emails_reported` | `tools/mail.py` | `ids: list[str]` | `dict` | Records ids from last `check_new_mail` into `reported_items` as `delivered`; others → `rejected`. Never mutates mailbox. |
| `list_email_labels` | `tools/mail.py` | — | `list[dict]` | All mailboxes as `{path, role, total, unread}` sorted by path. Read-only. |
| `add_email_label` | `tools/mail.py` | `email_ids: list[str]` (1-50), `label: str` | `dict` | Label must start with `bot/` (enforced by `_validate_bot_label`); missing `bot/...` mailboxes are created. `Email/set` patches `mailboxIds/<id>: true`. Returns `{label, updated, failed}`. |
| `remove_email_label` | `tools/mail.py` | same | `dict` | Same `bot/` restriction; errors if label missing (never creates). Patches `mailboxIds/<id>: null`. |
| `list_wilma_messages` | `tools/wilma.py` | `student?, folder="inbox", unread_only=False, limit=20` | `dict` | Per child `{student, student_name, messages[]}`; newest first. `student` = name substring or number. |
| `read_wilma_message` | `tools/wilma.py` | `message_id: int, student?` | `dict` | Full body (markdown), recipients, replies. Without `student` tries each child. |
| `find_wilma_message` | `tools/wilma.py` | `subject, sent_at?, student?` | `dict` | Resolves a "Viesti Wilmasta" notification email to the real message. `{status: found/ambiguous/not_found}`; dedups the same message across children (`students` lists them). `check_new_mail` adds `hint` to such emails when `wilma_url` is set. |
| `list_wilma_news` | `tools/wilma.py` | `student?, since?, include_older=False, limit=20` | `dict` | Bulletins (tiedotteet) per child: dated newest first (filtered by `since`, pinned always kept), then undated pinned, then archived if `include_older`. Hinted for "Uusia tiedotteita" emails. |
| `read_wilma_news` | `tools/wilma.py` | `news_id: int, student?` | `dict` | Full bulletin: markdown body, `links` (attachments are links), author, published. Without `student` tries each child. |
| `set_user_preference` | `tools.py:618` | `key, value` | `dict` | → `memory.set_preference`. |
| `add_user_fact` | `tools.py:635` | `text` | `dict` | → `memory.add_fact`. |
| `add_user_instruction` | `tools.py:658` | `text` | `dict` | → `memory.add_instruction`. Behavioural rule. |
| `forget_user_memory` | `tools.py:678` | `matcher` | `dict` | → `memory.forget`. Returns `{status: removed/ambiguous/not_found, ...}`. |
| `get_user_memory` | `tools.py:700` | none | `{markdown: str}` | Full memory file. |
| `append_to_inbox` | `tools/inbox.py` | `text` | `dict` | Appends `- YYYY-MM-DD HH:MM — text` to `<vault_path>/INBOX.md` (fixed name, no path arg; created if missing; `fcntl.flock` on the append fd). Errors if `vault_path` is not a dir. |
| `search_conversation_history` | `tools/conversation_history.py` | `query, limit=10` | `dict` | `history.search_messages`: case-insensitive substring match (FTS5 trigram index `turns_fts`; LIKE scan for queries under 3 chars) over user text, assistant replies and tool results (role `tool_result`; the search tool's own results excluded; tool calls not indexed) from the `turns` table and the legacy `messages` table, newest first; content is a ~500-char excerpt centred on the first match (`_excerpt`). Scheduled runs appear too: surface `heartbeat-<id>` = a run that sent nothing. `surface` = scope string, or `"cli"` for legacy bare-timestamp rows (`:44`). |
| `system_info` | `tools/system_info.py` | — | `dict` | Read-only host snapshot: hostname, OS, arch, CPU model (`sysctl` on macOS, `/proc/cpuinfo` on Linux, `platform` fallback), core counts, load avg, memory/disk in GiB, uptime (`psutil`), Python version, `in_container` (`/.dockerenv`); adds `note` only in a container. No IPs/users/env/processes. |
| `search_vault` | `tools.py:725` | `query, max_results=20, context_lines=1` | `dict` | ripgrep wrapper via `vault_search.search`. |
| `read_note` | `tools.py:748` | `path` | `dict` | Vault note read via `vault_search.read`. |
| `escalate_to_big_model` | `tools.py:768` | `query, reason` | `dict` | Calls big model with current session snapshot. Returns `{status, model, reason, reply}`. Disabled if `cfg.escalation_enabled=False`. |

## MCP tools (`mcp_client.py`)

Not `@tool`-decorated: `mcp_client._register` writes `registry.Tool(func=<closure>, schema=<mapped>, args_model=None)` directly into `TOOLS` at startup (after `import tools`, so native names win on collision — skipped with a warning).
- Name `<server>_<remote>` sanitised to `[A-Za-z0-9_-]`, clipped to 64. Description `[<server>] <desc>` (≤1024). `input_schema` passed through minus `$schema`/`title`; `$ref`/`x-mcp-header` etc. untouched.
- `args_model=None` → no local validation; the server's `is_error` text comes back as `Error: ...`.
- `parallel_safe` left at `False` (remote side effects unknown), so a round containing any MCP call runs sequentially.
- Result: `{"source": "mcp:<server>", "untrusted": true, "result": structured_content (unwrapped if just {"result": x}) or joined text}`; image/audio/blob → `[... N bytes omitted]` placeholders. Over 20000 chars (`_RESULT_CHAR_LIMIT`) → clipped JSON/text string ending `…[truncated N chars]`.
- Timeout (`call_timeout_seconds`) / transport failure → `Error: mcp <server>.<tool> ...` string; failure stored in `status()` `error`.
- Listed automatically by `read_manual` / `/manual` (iterates `TOOLS`). `/status` shows per-server up/down + tool names.
- Current real server: GitHub remote (read-only), `include: [get_me, search_repositories, list_issues, issue_read, actions_list]` → `github_get_me` etc. Remote tool names are consolidated with a `method` arg (`issue_read` method `get`/`get_comments`; `actions_list` method `list_workflow_runs`).

## `_MEMORY_MUTATORS` set

`chat_loop.py:227` — must include any tool that mutates `memory.md` or the heartbeat ledger:
```python
{
    "set_user_preference",
    "add_user_fact",
    "add_user_instruction",
    "forget_user_memory",
    "create_heartbeat_action",
    "cancel_heartbeat_action",
}
```
Adding a new memory-mutating tool? Update this set, else mid-loop system rebuild won't fire.

## Tool-result format

`_run_tool` (`chat_loop.py:274`):
- Catches all `Exception` and returns `f"Error: {e}"` as the result.
- Otherwise returns the function's return value (any JSON-serializable shape).

`_chat_with_provider` then serializes via `json.dumps(result, ensure_ascii=False)` into a `ToolResultMessage(call_id, name, content)`; the provider's `_to_wire` turns that into its envelope on the next call. That same `content` string is what `Session.commit` persists to the `turns` table, **uncut** — keep tool outputs bounded (see `gotchas.md#turns-table-growth`).

## Slash command wiring (`frontends/commands.py`, re-exported via `frontends/common.py`)

Each tool that wants a slash command needs:
1. **Parser**: `parse_<name>_args(args: str) -> dict` (uses `argparse` via `_ArgParser` that raises `ValueError`, or manual parse for free-form).
2. **Formatter**: `format_<name>_result(result: dict) -> str` — markdown-friendly for Discord; HTML conversion happens automatically for Telegram.
3. **Registry entry**: `TOOL_COMMANDS["<slash>"] = ("<tool_registry_name>", parser, formatter)` (`frontends/commands.py:401`).
4. **Command spec**: a `CommandSpec` row in `common.COMMANDS` (`frontends/commands.py:39`) so `/help`, Telegram's BotFather menu and `canonicalize()` know it.

Currently: `train`, `weather`, `mail`, `search`, `wilma`. Both frontends dispatch via the `canon in common.TOOL_COMMANDS` branch (`frontends/telegram.py:272 _dispatch_command_locked`, `frontends/discord.py:190 _discord_dispatch_command`), running the tool in an executor.

## Adding a new tool

1. Define pydantic args model (or skip for zero-arg) in a new `tools/<domain>.py`; re-export from `tools/__init__.py` (or let `/add-tool` do both).
2. Define function decorated with `@tool(description="...", args=Model)` (add `parallel_safe=True` only if it is read-only and thread-safe). Keep description model-friendly — it's the prompt that decides when the tool fires. Keep results bounded: they are persisted verbatim in `turns`.
3. If memory-mutating: add name to `_MEMORY_MUTATORS` in `chat_loop.py`.
4. Optional slash command: add parser + formatter + `TOOL_COMMANDS` entry + `CommandSpec` in `frontends/commands.py`; the Telegram bot menu and `/help` derive from `COMMANDS` automatically.
5. Test: `tests/test_tools_registration.py` already verifies registration.
6. Test: `tests/test_routing.py` for slash dispatch.

## httpx client lifetime

`_HTTP = httpx.Client(headers={...}, timeout=15.0)` at module level in `tools/_http.py`. Shared across all tool modules. Connection pool persists for the lifetime of the process. Don't add a `close()` — recreating per-call doubles latency.

## Fastmail session caching

`_FM_SESSION` and `_FM_MAILBOXES` are lazily populated module-level globals. Reset them by restarting the bot (`_fm_invalidate_mailboxes()` clears the mailbox cache after label creation). Label writes need a Fastmail API token with mail write access; read-only tokens fail with forbidden/accountReadOnly. If Fastmail rotates the token, restart.

## Escalation tool details

`escalate_to_big_model(query, reason)`:
1. Disabled if `cfg.escalation_enabled=False` → returns `{status: disabled}`.
2. Reads `chat_loop._active_session.get()` (ContextVar, a scope-less `Session` copy): system + completed exchanges of the current turn, including earlier tool results from this turn, excluding the in-flight escalate call.
3. `sub = snapshot.snapshot()`. The snapshot is taken before each local provider call, so it normally already ends with the user's message or this turn's tool results: then a fixed `_ESCALATION_NOTE` is appended to `sub.system` and no user message is added, so the big model never sees the question twice. `reason`/`query` are model-generated (possibly steered by untrusted mail/vault/MCP content) and are deliberately never put in the system prompt. Only when the snapshot ends with an assistant message (or there is no active session) is `[escalation: {reason}] {query}` appended as a user turn.
4. Calls `chat_loop._chat_with_provider(big, sub, exclude_tools={"escalate_to_big_model"})` — recursion-prevented; `sub.commit` is in-memory (no scope).
5. Returns `{"status":"ok","model":"<provider>:<model>","reason","reply"}`.

The local model sees `reply` as a tool result and produces user-facing text. The escalation sub-conversation is **not** appended to the active session history (nor to `turns`) — only the tool result and the synthesized response are.

## URLs that contain secrets

Use `tools._http.fetch_private(url, what, params=)` for feed URLs and query-string API keys. httpx puts the full URL in its exceptions, which would reach the model, the chat and the log; `fetch_private` errors name only `what`. It also caps the response size.
