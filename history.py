import json
import logging
import sqlite3
import threading
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from config import xdg_data_dir
from messages import Message, message_from_dict, message_to_dict

log = logging.getLogger(__name__)

# False when this SQLite build lacks FTS5 / the trigram tokenizer (< 3.34):
# search_messages then falls back to the LIKE scan and nothing is indexed.
_fts_available = True


def _db_path() -> Path:
    return xdg_data_dir() / "history.db"


def _init(path: Path) -> sqlite3.Connection:
    # check_same_thread=False: tools run in executor threads; all access goes
    # through _LOCK below.
    conn = sqlite3.connect(path, check_same_thread=False)
    # WAL: readers and one writer proceed concurrently, so a second process
    # (another bot.py, a script, the sqlite3 CLI) doesn't hit "database is
    # locked". Persistent in the file; NORMAL is the recommended WAL pairing.
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        log.warning("history.db: WAL unavailable (journal_mode=%s) at %s", mode, path)
    conn.execute("PRAGMA synchronous=NORMAL")
    # Legacy plain-text turn log (pre-``turns``); read by search only, never
    # written any more.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT    NOT NULL,
            ts      TEXT    NOT NULL,
            role    TEXT    NOT NULL,
            content TEXT    NOT NULL
        )
    """)
    # Canonical conversation store: one row per ``messages.Message`` (JSON
    # payload tagged by ``kind``) plus ``boundary`` rows written by ``/new``.
    # A session's live history is every row after its latest boundary.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS turns (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT    NOT NULL,
            ts      TEXT    NOT NULL,
            kind    TEXT    NOT NULL,
            payload TEXT    NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS turns_session_id ON turns (session, id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            ts                TEXT    NOT NULL,
            provider          TEXT    NOT NULL,
            model             TEXT    NOT NULL,
            prompt_tokens     INTEGER NOT NULL,
            completion_tokens INTEGER NOT NULL,
            cost_usd          REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS heartbeat_state (
            action_id     TEXT    PRIMARY KEY,
            last_run      TEXT,
            failure_count INTEGER NOT NULL DEFAULT 0,
            last_failed   TEXT,
            updated_at    TEXT    NOT NULL,
            meta          TEXT    NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS known_chats (
            frontend   TEXT NOT NULL,
            chat_id    TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL,
            meta       TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (frontend, chat_id)
        )
    """)
    # Shared "already handled" ledger for every watcher pipeline (mail, wilma,
    # …): an item that reached the model is terminal whichever way the model
    # answered. ``outcome`` is ``delivered`` / ``dismissed`` (per batch, not
    # per item — see ai-docs/mail-pipeline-plan.md).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reported_items (
            source            TEXT NOT NULL,
            external_id       TEXT NOT NULL,
            outcome           TEXT NOT NULL,
            first_reported_at TEXT NOT NULL,
            PRIMARY KEY (source, external_id)
        )
    """)
    # One row per pipeline run; ``steps`` is a JSON list of
    # ``{name, ms, note}`` written by the runner in a ``finally`` block.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_runs (
            run_id      TEXT PRIMARY KEY,
            pipeline    TEXT NOT NULL,
            action_id   TEXT NOT NULL,
            started_at  TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            outcome     TEXT NOT NULL,
            error       TEXT,
            steps       TEXT NOT NULL DEFAULT '[]'
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS pipeline_runs_pipeline_started"
        " ON pipeline_runs (pipeline, started_at)"
    )
    # Notes about a day, for the morning brief. ``session`` is the chat the note
    # was added in; it decides who may see it. Days are ISO dates, inclusive.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dated_notes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session    TEXT NOT NULL,
            first_day  TEXT NOT NULL,
            last_day   TEXT NOT NULL,
            text       TEXT NOT NULL,
            created_at TEXT NOT NULL,
            removed_at TEXT
        )
    """)
    conn.commit()
    _init_fts(conn)
    return conn


# Searchable text of a ``turns`` row, and the exclusion of the search tool's own
# results (indexing them would make a search match earlier search output).
_TURN_TEXT_SQL = """CASE kind
    WHEN 'user' THEN json_extract(payload, '$.content')
    WHEN 'tool_result' THEN json_extract(payload, '$.content')
    ELSE json_extract(payload, '$.text')
END"""
_SEARCH_TOOL = "search_conversation_history"
_NOT_SEARCH_RESULT_SQL = (
    f"COALESCE(json_extract(payload, '$.name'), '') != '{_SEARCH_TOOL}'"
)


def _init_fts(conn: sqlite3.Connection) -> None:
    """Create the ``turns_fts`` search index and backfill it once when empty.

    Trigram tokens keep ``search_messages`` a case-insensitive substring match
    (Finnish inflections defeat word tokens); queries under 3 characters can't
    use it and take the LIKE path.
    """
    global _fts_available
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
                content, session UNINDEXED, ts UNINDEXED, role UNINDEXED,
                tokenize = 'trigram'
            )
        """)
    except sqlite3.OperationalError as exc:
        if _fts_available:
            log.warning("history.db: FTS5 trigram unavailable (%s); search scans", exc)
        _fts_available = False
        return
    has_rows = conn.execute("SELECT 1 FROM turns_fts LIMIT 1").fetchone()
    if (
        has_rows
        and conn.execute(
            "SELECT 1 FROM turns_fts WHERE role = 'tool_result' LIMIT 1"
        ).fetchone()
    ):
        return
    # An index built before tool results were indexed gets just those, once;
    # an empty index gets everything. Rows are only ever added.
    kinds = "('tool_result')" if has_rows else "('user', 'assistant', 'tool_result')"
    try:
        conn.execute(f"""
            INSERT INTO turns_fts (content, session, ts, role)
            SELECT content, session, ts, role FROM (
                SELECT session, ts, kind AS role, {_TURN_TEXT_SQL} AS content
                FROM turns WHERE kind IN {kinds} AND {_NOT_SEARCH_RESULT_SQL}
                ORDER BY id
            )
            WHERE content IS NOT NULL AND content != ''
        """)
        if not has_rows:
            conn.execute("""
                INSERT INTO turns_fts (content, session, ts, role)
                SELECT content, session, ts, role FROM messages
                WHERE content != '' ORDER BY id
            """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# One shared connection per db path (tests repoint XDG_DATA_HOME), serialised by a lock.
_LOCK = threading.Lock()
_shared: tuple[Path, sqlite3.Connection] | None = None


def _conn() -> sqlite3.Connection:
    """Caller must hold _LOCK."""
    global _shared
    path = _db_path()
    if _shared is None or _shared[0] != path:
        _shared = (path, _init(path))
    return _shared[1]


def _now() -> str:
    return datetime.now(UTC).isoformat()


# --- turns: canonical per-session conversation history ---

_BOUNDARY = "boundary"


def _last_boundary_id(db: sqlite3.Connection, session: str) -> int:
    row = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM turns WHERE session = ? AND kind = ?",
        (session, _BOUNDARY),
    ).fetchone()
    return int(row[0])


def turns_load(session: str) -> list[Message]:
    """Live history for ``session``: every message after its latest ``/new``."""
    with _LOCK:
        db = _conn()
        since = _last_boundary_id(db, session)
        rows = db.execute(
            "SELECT payload FROM turns WHERE session = ? AND id > ? AND kind != ? "
            "ORDER BY id",
            (session, since, _BOUNDARY),
        ).fetchall()
    return [message_from_dict(json.loads(payload)) for (payload,) in rows]


def turns_last_ts(session: str) -> str | None:
    """ISO timestamp of the newest live (post-boundary) row, or None if empty."""
    with _LOCK:
        db = _conn()
        since = _last_boundary_id(db, session)
        row = db.execute(
            "SELECT MAX(ts) FROM turns WHERE session = ? AND id > ? AND kind != ?",
            (session, since, _BOUNDARY),
        ).fetchone()
    return row[0]


def turns_window(session: str, limit: int) -> tuple[list[Message], int]:
    """The most recent live messages, at most ``limit`` (0 = all).

    The cut is moved back to the ``user`` row that opened that turn, so an
    assistant tool call is never split from its results. Returns ``(messages, skipped)`` where ``skipped`` is how
    many older live rows were left out.
    """
    with _LOCK:
        db = _conn()
        since = _last_boundary_id(db, session)
        rows = db.execute(
            "SELECT kind, payload FROM turns WHERE session = ? AND id > ? "
            "AND kind != ? ORDER BY id",
            (session, since, _BOUNDARY),
        ).fetchall()
    start = 0
    if limit > 0 and len(rows) > limit:
        # Walk back to the user row that opened the turn, so the window keeps
        # at least ``limit`` messages and never starts mid tool round.
        start = len(rows) - limit
        while start > 0 and rows[start][0] != "user":
            start -= 1
    return [message_from_dict(json.loads(p)) for _, p in rows[start:]], start


def turns_append(session: str, new: Sequence[Message]) -> None:
    """Persist ``new`` in order, atomically (all rows or none)."""
    if not new:
        return
    ts = _now()
    dicts = [message_to_dict(m) for m in new]
    rows = [(session, ts, d["kind"], json.dumps(d, ensure_ascii=False)) for d in dicts]
    fts_rows = [
        (text, session, ts, d["kind"]) for d in dicts if (text := _searchable_text(d))
    ]
    with _LOCK:
        db = _conn()
        try:
            db.executemany(
                "INSERT INTO turns (session, ts, kind, payload) VALUES (?, ?, ?, ?)",
                rows,
            )
            if _fts_available and fts_rows:
                db.executemany(
                    "INSERT INTO turns_fts (content, session, ts, role)"
                    " VALUES (?, ?, ?, ?)",
                    fts_rows,
                )
            db.commit()
        except Exception:
            db.rollback()
            raise


def _searchable_text(d: dict) -> str:
    """Indexed text of a ``message_to_dict`` row (the search tool's own results excluded)."""
    match d["kind"]:
        case "user" | "tool_result" if d.get("name") != _SEARCH_TOOL:
            return d.get("content") or ""
        case "assistant":
            return d.get("text") or ""
    return ""


def turns_reset(session: str) -> None:
    """Start a fresh conversation for ``session`` (older rows stay searchable)."""
    with _LOCK:
        db = _conn()
        db.execute(
            "INSERT INTO turns (session, ts, kind) VALUES (?, ?, ?)",
            (session, _now(), _BOUNDARY),
        )
        db.commit()


def turns_count(session: str) -> int:
    """Number of live (post-boundary) messages for ``session``."""
    with _LOCK:
        db = _conn()
        since = _last_boundary_id(db, session)
        row = db.execute(
            "SELECT COUNT(*) FROM turns WHERE session = ? AND id > ? AND kind != ?",
            (session, since, _BOUNDARY),
        ).fetchone()
    return int(row[0])


def prune_before(cutoff: str) -> int:
    """Delete conversation rows and dated notes older than ``cutoff`` (UTC ISO timestamp).

    The one place history is ever deleted, and only when the operator sets
    ``history_retention_days``. One append shares one timestamp, so a tool call
    and its results always go together. Returns the number of rows removed.
    """
    with _LOCK:
        db = _conn()
        try:
            removed = db.execute("DELETE FROM turns WHERE ts < ?", (cutoff,)).rowcount
            removed += db.execute(
                "DELETE FROM messages WHERE ts < ?", (cutoff,)
            ).rowcount
            if _fts_available:
                db.execute("DELETE FROM turns_fts WHERE ts < ?", (cutoff,))
            # A note is old once its day has passed, whenever it was written.
            removed += db.execute(
                "DELETE FROM dated_notes WHERE last_day < ? OR removed_at < ?",
                (cutoff[:10], cutoff),
            ).rowcount
            db.commit()
        except Exception:
            db.rollback()
            raise
    return removed


def search_messages(
    query: str, limit: int, sessions: Collection[str] | None = None
) -> list[tuple[str, str, str, str]]:
    """Case-insensitive substring match over user text, assistant replies and
    tool results, newest first: ``(ts, session, role, content)``.

    Covers the ``turns`` table (tool calls and the search tool's own results
    excluded) and the legacy
    ``messages`` table from before it existed. Uses the ``turns_fts`` trigram
    index; queries under 3 characters (or no FTS5) scan with LIKE instead.
    ``sessions`` limits the search to those conversations (None = all).
    """
    only = ""
    scope: tuple[str, ...] = ()
    if sessions is not None:
        scope = tuple(sessions)
        only = f" AND session IN ({','.join('?' * len(scope))})"
    with _LOCK:
        db = _conn()  # initialises _fts_available on first use
        if _fts_available and len(query) >= 3:
            phrase = '"' + query.replace('"', '""') + '"'
            return db.execute(
                "SELECT ts, session, role, content FROM turns_fts"
                f" WHERE turns_fts MATCH ?{only} ORDER BY ts DESC LIMIT ?",
                (phrase, *scope, limit),
            ).fetchall()
        like = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return db.execute(
            f"""
                SELECT ts, session, role, content FROM (
                    SELECT ts, session, kind AS role, {_TURN_TEXT_SQL} AS content
                    FROM turns WHERE kind IN ('user', 'assistant', 'tool_result')
                        AND {_NOT_SEARCH_RESULT_SQL}
                    UNION ALL
                    SELECT ts, session, role, content FROM messages
                )
                WHERE content != '' AND content LIKE ? ESCAPE '\\'{only}
                ORDER BY ts DESC LIMIT ?
                """,
            (f"%{like}%", *scope, limit),
        ).fetchall()


def record_usage(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: float | None,
) -> None:
    with _LOCK:
        db = _conn()
        db.execute(
            "INSERT INTO usage (ts, provider, model, prompt_tokens, completion_tokens, cost_usd)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), provider, model, prompt_tokens, completion_tokens, cost_usd),
        )
        db.commit()


def usage_since(
    since_iso: str,
) -> list[tuple[str, str, int, int, int, float | None, int]]:
    """Per (provider, model): calls, prompt, completion, SUM(cost) (None if all unknown), calls with known cost."""
    with _LOCK:
        return (
            _conn()
            .execute(
                "SELECT provider, model, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens),"
                " SUM(cost_usd), COUNT(cost_usd) FROM usage WHERE ts >= ?"
                " GROUP BY provider, model ORDER BY provider, model",
                (since_iso,),
            )
            .fetchall()
        )


# --- heartbeat_state: per-action scheduler state (owned by heartbeat.py) ---
#
# One row per action id. ``last_run`` drives the due logic, ``failure_count`` /
# ``last_failed`` drive retry backoff, ``meta`` is a free-form JSON object for
# after-the-fact debugging (kind, channel, prompt snippet, last outcome, last
# error, …) that heartbeat.py merges on every write. This module stays
# heartbeat-agnostic: rows in, rows out, no imports of heartbeat.

HeartbeatStateRow = tuple[str, str | None, int, str | None, str, str]
"""(action_id, last_run, failure_count, last_failed, updated_at, meta_json)"""

_HB_COLS = "action_id, last_run, failure_count, last_failed, updated_at, meta"


def _merge_meta(db: sqlite3.Connection, action_id: str, patch: dict) -> str:
    row = db.execute(
        "SELECT meta FROM heartbeat_state WHERE action_id = ?", (action_id,)
    ).fetchone()
    return _merge_json(row[0] if row else None, patch)


def heartbeat_state_all() -> list[HeartbeatStateRow]:
    with _LOCK:
        return (
            _conn()
            .execute(f"SELECT {_HB_COLS} FROM heartbeat_state ORDER BY action_id")
            .fetchall()
        )


def heartbeat_state_get(action_id: str) -> HeartbeatStateRow | None:
    with _LOCK:
        return (
            _conn()
            .execute(
                f"SELECT {_HB_COLS} FROM heartbeat_state WHERE action_id = ?",
                (action_id,),
            )
            .fetchone()
        )


def heartbeat_mark_success(action_id: str, ran_at: str, meta: dict) -> None:
    """Stamp ``last_run`` and clear the failure counter."""
    with _LOCK:
        db = _conn()
        merged = _merge_meta(db, action_id, meta)
        db.execute(
            "INSERT INTO heartbeat_state"
            " (action_id, last_run, failure_count, last_failed, updated_at, meta)"
            " VALUES (?, ?, 0, NULL, ?, ?)"
            " ON CONFLICT(action_id) DO UPDATE SET"
            "  last_run = excluded.last_run, failure_count = 0, last_failed = NULL,"
            "  updated_at = excluded.updated_at, meta = excluded.meta",
            (action_id, ran_at, _now(), merged),
        )
        db.commit()


def heartbeat_mark_failure(action_id: str, failed_at: str, meta: dict) -> int:
    """Increment the failure counter; ``last_run`` is untouched. Returns the new count."""
    with _LOCK:
        db = _conn()
        merged = _merge_meta(db, action_id, meta)
        row = db.execute(
            "INSERT INTO heartbeat_state"
            " (action_id, last_run, failure_count, last_failed, updated_at, meta)"
            " VALUES (?, NULL, 1, ?, ?, ?)"
            " ON CONFLICT(action_id) DO UPDATE SET"
            "  failure_count = failure_count + 1, last_failed = excluded.last_failed,"
            "  updated_at = excluded.updated_at, meta = excluded.meta"
            " RETURNING failure_count",
            (action_id, failed_at, _now(), merged),
        ).fetchone()
        db.commit()
        return int(row[0])


def heartbeat_merge_meta(action_id: str, meta: dict) -> None:
    """Merge ``meta`` into the row (creating a bare one if absent); run/failure fields untouched."""
    with _LOCK:
        db = _conn()
        merged = _merge_meta(db, action_id, meta)
        db.execute(
            "INSERT INTO heartbeat_state (action_id, failure_count, updated_at, meta)"
            " VALUES (?, 0, ?, ?)"
            " ON CONFLICT(action_id) DO UPDATE SET"
            "  updated_at = excluded.updated_at, meta = excluded.meta",
            (action_id, _now(), merged),
        )
        db.commit()


def heartbeat_state_import(rows: list[HeartbeatStateRow]) -> int:
    """Bulk upsert (legacy JSON migration). Returns rows written."""
    with _LOCK:
        db = _conn()
        db.executemany(
            "INSERT INTO heartbeat_state"
            " (action_id, last_run, failure_count, last_failed, updated_at, meta)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(action_id) DO UPDATE SET"
            "  last_run = COALESCE(excluded.last_run, last_run),"
            "  failure_count = excluded.failure_count, last_failed = excluded.last_failed,"
            "  updated_at = excluded.updated_at, meta = excluded.meta",
            rows,
        )
        db.commit()
        return len(rows)


# --- known_chats: chats/channels each frontend has seen (heartbeat fan-out) ---
#
# One row per (frontend, chat_id). ``Channel.active_scopes()`` reads it so
# heartbeat alerts can be fanned out after a restart; ``meta`` is a JSON
# debugging aid (username, chat title, guild, …) merged on every touch.

KnownChatRow = tuple[str, str, str, str, str]
"""(frontend, chat_id, first_seen, last_seen, meta_json)"""


def _merge_known_chat_meta(
    db: sqlite3.Connection, frontend: str, chat_id: str, patch: dict
) -> str:
    row = db.execute(
        "SELECT meta FROM known_chats WHERE frontend = ? AND chat_id = ?",
        (frontend, chat_id),
    ).fetchone()
    return _merge_json(row[0] if row else None, patch)


def _merge_json(current_json: str | None, patch: dict) -> str:
    current: dict = {}
    if current_json:
        try:
            loaded = json.loads(current_json)
            if isinstance(loaded, dict):
                current = loaded
        except json.JSONDecodeError:
            current = {"_corrupt_meta": current_json}
    current.update({k: v for k, v in patch.items() if v is not None})
    return json.dumps(current, ensure_ascii=False, sort_keys=True)


def known_chat_touch(frontend: str, chat_id: str, meta: dict | None = None) -> bool:
    """Upsert a chat: insert sets ``first_seen``, every call bumps ``last_seen``
    and merges ``meta``. Returns True when the row was newly created."""
    now = _now()
    with _LOCK:
        db = _conn()
        merged = _merge_known_chat_meta(db, frontend, chat_id, meta or {})
        cur = db.execute(
            "INSERT INTO known_chats (frontend, chat_id, first_seen, last_seen, meta)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(frontend, chat_id) DO UPDATE SET"
            "  last_seen = excluded.last_seen, meta = excluded.meta"
            " RETURNING first_seen",
            (frontend, chat_id, now, now, merged),
        )
        row = cur.fetchone()
        db.commit()
        return bool(row) and row[0] == now


def known_chat_ids(frontend: str) -> list[str]:
    with _LOCK:
        rows = (
            _conn()
            .execute(
                "SELECT chat_id FROM known_chats WHERE frontend = ? ORDER BY chat_id",
                (frontend,),
            )
            .fetchall()
        )
    return [r[0] for r in rows]


def known_chats_all(frontend: str | None = None) -> list[KnownChatRow]:
    with _LOCK:
        db = _conn()
        if frontend is None:
            return db.execute(
                "SELECT frontend, chat_id, first_seen, last_seen, meta FROM known_chats"
                " ORDER BY frontend, chat_id"
            ).fetchall()
        return db.execute(
            "SELECT frontend, chat_id, first_seen, last_seen, meta FROM known_chats"
            " WHERE frontend = ? ORDER BY chat_id",
            (frontend,),
        ).fetchall()


def known_chats_import(frontend: str, chat_ids: list[str], meta: dict) -> int:
    """Bulk insert (legacy JSON migration); existing rows are left untouched."""
    now = _now()
    meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    with _LOCK:
        db = _conn()
        db.executemany(
            "INSERT OR IGNORE INTO known_chats (frontend, chat_id, first_seen, last_seen, meta)"
            " VALUES (?, ?, ?, ?, ?)",
            [(frontend, cid, now, now, meta_json) for cid in chat_ids],
        )
        db.commit()
        return len(chat_ids)


# --- reported_items: shared per-source "already handled" ledger ---
#
# Keyed by (source, external_id). Two operations only, so every watcher
# pipeline reuses the table without a pipeline-level abstraction.


def reported_ids(source: str, ids: Sequence[str]) -> set[str]:
    """Subset of ``ids`` already recorded for ``source``."""
    if not ids:
        return set()
    with _LOCK:
        db = _conn()
        placeholders = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT external_id FROM reported_items WHERE source = ?"
            f" AND external_id IN ({placeholders})",
            (source, *ids),
        ).fetchall()
    return {r[0] for r in rows}


def reported_mark(
    source: str, ids: Sequence[str], outcome: str, *, ts: str | None = None
) -> int:
    """Record ``ids`` as handled with ``outcome``; existing rows are kept
    (first outcome wins). Returns the number of ids passed in."""
    clean = list(dict.fromkeys(i for i in ids if i))
    if not clean:
        return 0
    when = ts or _now()
    with _LOCK:
        db = _conn()
        db.executemany(
            "INSERT OR IGNORE INTO reported_items"
            " (source, external_id, outcome, first_reported_at) VALUES (?, ?, ?, ?)",
            [(source, i, outcome, when) for i in clean],
        )
        db.commit()
    return len(clean)


def reported_count(source: str) -> int:
    with _LOCK:
        row = (
            _conn()
            .execute("SELECT COUNT(*) FROM reported_items WHERE source = ?", (source,))
            .fetchone()
        )
    return int(row[0])


# --- pipeline_runs: execution trace per watcher-pipeline run ---

PipelineRunRow = tuple[str, str, str, str, str, str, str | None, str]
"""(run_id, pipeline, action_id, started_at, finished_at, outcome, error, steps_json)"""


def pipeline_run_record(
    run_id: str,
    pipeline: str,
    action_id: str,
    started_at: str,
    finished_at: str,
    outcome: str,
    error: str | None,
    steps: list[dict],
) -> None:
    with _LOCK:
        db = _conn()
        db.execute(
            "INSERT OR REPLACE INTO pipeline_runs"
            " (run_id, pipeline, action_id, started_at, finished_at, outcome, error, steps)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                pipeline,
                action_id,
                started_at,
                finished_at,
                outcome,
                error,
                json.dumps(steps, ensure_ascii=False),
            ),
        )
        db.commit()


def pipeline_runs_latest() -> list[PipelineRunRow]:
    """The most recent run of each pipeline, ordered by pipeline name."""
    with _LOCK:
        return (
            _conn()
            .execute(
                "SELECT run_id, pipeline, action_id, started_at, finished_at, outcome,"
                " error, steps FROM pipeline_runs AS p WHERE started_at ="
                " (SELECT MAX(started_at) FROM pipeline_runs WHERE pipeline = p.pipeline)"
                " ORDER BY pipeline"
            )
            .fetchall()
        )


def pipeline_runs_recent(pipeline: str, limit: int = 10) -> list[PipelineRunRow]:
    with _LOCK:
        return (
            _conn()
            .execute(
                "SELECT run_id, pipeline, action_id, started_at, finished_at, outcome,"
                " error, steps FROM pipeline_runs WHERE pipeline = ?"
                " ORDER BY started_at DESC LIMIT ?",
                (pipeline, limit),
            )
            .fetchall()
        )


# --- dated notes (morning brief) ---


class DatedNote(NamedTuple):
    id: int
    first_day: str
    last_day: str
    text: str


def _session_filter(sessions: Collection[str] | None) -> tuple[str, tuple[str, ...]]:
    """SQL condition and parameters for "one of these chats" (None = any)."""
    if sessions is None:
        return "", ()
    return f" AND session IN ({','.join('?' * len(sessions))})", tuple(sessions)


def dated_note_add(session: str, first_day: str, last_day: str, text: str) -> DatedNote:
    with _LOCK:
        db = _conn()
        cur = db.execute(
            "INSERT INTO dated_notes (session, first_day, last_day, text, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (session, first_day, last_day, text, _now()),
        )
        db.commit()
    assert cur.lastrowid is not None
    return DatedNote(cur.lastrowid, first_day, last_day, text)


def dated_notes(
    first_day: str, last_day: str, sessions: Collection[str] | None = None
) -> list[DatedNote]:
    """Notes touching the inclusive range, oldest day first."""
    only, params = _session_filter(sessions)
    with _LOCK:
        rows = (
            _conn()
            .execute(
                "SELECT id, first_day, last_day, text FROM dated_notes"
                f" WHERE removed_at IS NULL AND last_day >= ? AND first_day <= ?{only}"
                " ORDER BY first_day, id",
                (first_day, last_day, *params),
            )
            .fetchall()
        )
    return [DatedNote(*r) for r in rows]


def dated_note_remove(note_id: int, sessions: Collection[str] | None = None) -> bool:
    """Mark a note removed. False if it is unknown, removed or in another chat."""
    only, params = _session_filter(sessions)
    with _LOCK:
        db = _conn()
        cur = db.execute(
            "UPDATE dated_notes SET removed_at = ?"
            f" WHERE id = ? AND removed_at IS NULL{only}",
            (_now(), note_id, *params),
        )
        db.commit()
    return cur.rowcount > 0
