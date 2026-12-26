# Plan: family butler as a second metalclaw instance

Status (2026-12-24): steps 1-5 **implemented**; step 6 (deployment) not done. As built: `config.md`, `tools.md`, `pipelines.md`, `frontends.md`. Example config: `config.butler.example.yaml`.

**Goal:** replace hovimestari with a separate metalclaw instance in the family Telegram group. It sends the morning brief, follows the conversation, and replies only when tagged or replied to.

**Rule for every step:** same code on metalclaw main, different config. With the personal bot's config unchanged, its behaviour stays the same. Steps are merged in this order.

## 1. Instance settings (`config.py`, `chat_loop.py`)
- Make persona and reply language configurable; unset keeps today's prompt.
- Add a tool allowlist, applied to both the schemas sent and tool execution; unset means all tools. The butler gets no mail, Wilma or vault tools.
- Add a way for a tool to be offered only when its config is present. Use it for the new tools below; existing tools stay as they are.
- Add family members (name, birthday, Telegram user ID) to config, not `memory.md`, whose prompt summary is cut at 600 characters.

## 2. Calendar tool (ported from hovimestari)
- Several iCal feeds, recurring events, all-day dates, holiday flag. Fetched live with a short cache, no new table.
- Offered only when feeds are configured.

## 3. Other data tools
- Electricity prices and school lunch, each offered only when configured.
- Weather: more days, hourly data for today, wind and UV as optional arguments; the default output stays the same.

## 4. Morning brief (`pipelines/brief.py`)
- Gather all data in code, then make one model call using the ported `prompts.json` text. A failed source is noted and never blocks the brief.
- Runs only when listed under `heartbeat_pipelines`: 07:30 Europe/Helsinki. Delivery puts it in the chat's history, so replies have context.

## 5. Group listening (`frontends/telegram.py`, `frontends/common.py`)
- First add tests that pin down current private-chat behaviour; this is the riskiest edit for the personal bot.
- Allowlist group chat IDs. Unset keeps today's behaviour; once set, all other groups are ignored. Private chats keep the sender allowlist.
- Untagged message: store as `Name: text` under the chat lock, with no model call and no reply.
- `@bot` mention or reply to the bot: run a normal turn with the sender's name. Tell the model that untagged messages are background, not requests.
- Debounce by chat and sender, so two people's messages never merge.
- Optional owner setting that restricts admin commands (`/new`, `/status`, `/heartbeat`, ...); unset keeps them open to allowed senders.
- Save lasting facts only when someone asks; no automatic extraction.
- Optional history retention, covering `turns` and its search index. Off by default because it deletes data; 30 days for the butler.

## 6. Deploy and switch over
- Separate compose project with its own bot token, config, memory directory and volumes; nothing shared with the personal bot. Start with Gemini through litellm.
- Settings: 5-minute heartbeat, 24-hour idle reset, about 150 messages of history (check the 60,000-character cap too).
- Briefs can go to a private chat after step 4. The bot joins the family group only after step 5.
- Turn off privacy mode in BotFather, then add the bot to the group (re-add it if it is already there). Tell the family it reads along and that recent chat goes to Google when it is tagged.
- Run alongside hovimestari for 1–2 weeks, compare briefs, then disable `hovimestari.timer`.

## Checks
- Each step: existing tests pass, and with none of the new settings the system prompt and tool list are identical to before.
- Tests without network or model calls: untagged stays silent but is stored, tag and reply trigger a turn, unknown group is ignored, blocked and unconfigured tools cannot run, recurring and all-day events, brief with a failed source, retention off deletes nothing.
- Update the matching `ai-docs/` files with each step.
