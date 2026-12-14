"""Persistent SQLite / PostgreSQL storage and LangGraph checkpoint saver for Agent K."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "spark_history.db"

CONTEXT_HISTORY_LIMIT = 6
CONTEXT_MESSAGE_MAX_CHARS = 500

_SQLITE_WRITE_LOCK = threading.RLock()
_INIT_LOCK = threading.Lock()
_DB_INITIALIZED = False

_PG_POOL_LOCK = threading.Lock()
_PG_POOL: Any = None
_PG_SAVER: Any = None


def get_database_url() -> str:
    """Return configured PostgreSQL connection URL if set, else empty string."""
    return (os.getenv("DATABASE_URL") or "").strip()


def is_postgres_enabled() -> bool:
    """Return True when DATABASE_URL points to PostgreSQL."""
    url = get_database_url().lower()
    return url.startswith(("postgres://", "postgresql://"))


def _get_pg_pool():
    """Return or lazily create a shared psycopg_pool.ConnectionPool for 500+ users."""
    global _PG_POOL
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        max_size = int((os.getenv("PG_POOL_MAX_SIZE") or "40").strip())
        min_size = int((os.getenv("PG_POOL_MIN_SIZE") or "2").strip())
        _PG_POOL = ConnectionPool(
            conninfo=get_database_url(),
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=True,
        )
    return _PG_POOL


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with microseconds for reliable ordering."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def get_db() -> sqlite3.Connection:
    """Open a SQLite connection without per-call journal PRAGMA switches (set once in init_db)."""
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def _read_db() -> Iterator[tuple[Any, bool]]:
    """Yield (conn, is_pg) and always close/return the connection cleanly."""
    if is_postgres_enabled():
        with _get_pg_pool().connection() as conn:
            yield conn, True
        return

    conn = get_db()
    try:
        yield conn, False
    finally:
        conn.close()


@contextmanager
def _write_db() -> Iterator[tuple[Any, bool]]:
    """Yield a serialized write transaction (BEGIN IMMEDIATE + RLock on SQLite, pooled tx on Postgres)."""
    if is_postgres_enabled():
        with _get_pg_pool().connection() as conn:
            try:
                yield conn, True
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return

    with _SQLITE_WRITE_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            yield conn, False
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


def _sql(query: str, is_pg: bool) -> str:
    """Convert SQLite '?' placeholders cleanly to PostgreSQL '%s' when using psycopg."""
    return query.replace("?", "%s") if is_pg else query


def init_db() -> None:
    """Initialize chat history, LangGraph thread state, tool logs, approvals, and preferences."""
    global _DB_INITIALIZED
    with _INIT_LOCK:
        if is_postgres_enabled():
            with _write_db() as (conn, _is_pg):
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chats (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        owner_token TEXT NOT NULL DEFAULT '',
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    "ALTER TABLE chats ADD COLUMN IF NOT EXISTS owner_token TEXT NOT NULL DEFAULT ''"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chats_owner_updated ON chats(owner_token, updated_at DESC)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id BIGSERIAL PRIMARY KEY,
                        chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        attachment_info TEXT,
                        sources_json TEXT,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id, id)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tool_logs (
                        id BIGSERIAL PRIMARY KEY,
                        chat_id TEXT,
                        thread_id TEXT,
                        tool_name TEXT NOT NULL,
                        args_json TEXT,
                        result_text TEXT,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS approval_history (
                        approval_id TEXT PRIMARY KEY,
                        chat_id TEXT,
                        thread_id TEXT,
                        tool_name TEXT NOT NULL,
                        args_json TEXT,
                        reason TEXT,
                        decision TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        decided_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_preferences (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scheduled_reminders (
                        id TEXT PRIMARY KEY,
                        message TEXT NOT NULL,
                        run_at TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL,
                        fired_at TEXT
                    )
                    """
                )
            _DB_INITIALIZED = True
            return

        with _SQLITE_WRITE_LOCK:
            conn = get_db()
            try:
                # Set WAL and NORMAL synchronous mode once at startup so concurrent requests never lock switching modes.
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chats (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        owner_token TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                chat_cols = {row[1] for row in conn.execute("PRAGMA table_info(chats)").fetchall()}
                if "owner_token" not in chat_cols:
                    conn.execute("ALTER TABLE chats ADD COLUMN owner_token TEXT NOT NULL DEFAULT ''")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chats_owner_updated ON chats(owner_token, updated_at DESC)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        attachment_info TEXT,
                        sources_json TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE
                    )
                    """
                )
                cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
                if "sources_json" not in cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN sources_json TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id, id)"
                )

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_threads (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        parent_checkpoint_id TEXT,
                        type TEXT,
                        checkpoint BLOB NOT NULL,
                        metadata BLOB NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_writes (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        idx INTEGER NOT NULL,
                        channel TEXT NOT NULL,
                        type TEXT,
                        value BLOB,
                        task_path TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tool_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id TEXT,
                        thread_id TEXT,
                        tool_name TEXT NOT NULL,
                        args_json TEXT,
                        result_text TEXT,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS approval_history (
                        approval_id TEXT PRIMARY KEY,
                        chat_id TEXT,
                        thread_id TEXT,
                        tool_name TEXT NOT NULL,
                        args_json TEXT,
                        reason TEXT,
                        decision TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        decided_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_preferences (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scheduled_reminders (
                        id TEXT PRIMARY KEY,
                        message TEXT NOT NULL,
                        run_at TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL,
                        fired_at TEXT
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()
        _DB_INITIALIZED = True


def generate_chat_title(prompt_text: str, attachment_name: str | None = None) -> str:
    """Build a concise 4-6 word title from the first user message."""
    cleaned = re.sub(r"\s+", " ", (prompt_text or "").strip())
    if cleaned and cleaned != "Please analyze and describe this attachment.":
        words = cleaned.split(" ")
        title = " ".join(words[:6])
        if len(words) > 6:
            title += "..."
        return title[:60]
    if attachment_name:
        return f"Attachment: {attachment_name}"[:60]
    return "New Chat"


def create_chat_row(title: str = "New Chat", owner_token: str = "") -> dict:
    """Insert a new chat session into storage and return it."""
    import uuid

    chat_id = str(uuid.uuid4())
    now = utc_now()
    clean_title = (title or "New Chat").strip()[:80] or "New Chat"
    clean_owner = (owner_token or "").strip()[:128]
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql(
                "INSERT INTO chats (id, title, owner_token, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                is_pg,
            ),
            (chat_id, clean_title, clean_owner, now, now),
        )
    return {
        "id": chat_id,
        "title": clean_title,
        "created_at": now,
        "updated_at": now,
    }


def get_chat_row(chat_id: str, owner_token: str | None = None) -> dict | None:
    """Fetch a single chat metadata row by ID, optionally scoped to an owner token."""
    with _read_db() as (conn, is_pg):
        if owner_token is not None:
            row = conn.execute(
                _sql("SELECT id, title, created_at, updated_at FROM chats WHERE id = ? AND owner_token = ?", is_pg),
                (chat_id, owner_token),
            ).fetchone()
        else:
            row = conn.execute(
                _sql("SELECT id, title, created_at, updated_at FROM chats WHERE id = ?", is_pg),
                (chat_id,),
            ).fetchone()
    return dict(row) if row else None


def list_all_chats(owner_token: str | None = None) -> list[dict]:
    """Return saved chats ordered by updated_at DESC, optionally filtered by owner token."""
    with _read_db() as (conn, is_pg):
        if owner_token is not None:
            rows = conn.execute(
                _sql(
                    """
                    SELECT id, title, created_at, updated_at
                    FROM chats
                    WHERE owner_token = ?
                    ORDER BY updated_at DESC
                    """,
                    is_pg,
                ),
                (owner_token,),
            ).fetchall()
        else:
            order_clause = "ORDER BY updated_at DESC" if is_pg else "ORDER BY updated_at DESC, rowid DESC"
            rows = conn.execute(
                f"""
                SELECT id, title, created_at, updated_at
                FROM chats
                {order_clause}
                """
            ).fetchall()
    return [dict(r) for r in rows]


def get_chat_messages(chat_id: str) -> list[dict]:
    """Return chronological messages for a saved chat."""
    with _read_db() as (conn, is_pg):
        rows = conn.execute(
            _sql(
                """
                SELECT id, chat_id, role, content, attachment_info, sources_json, created_at
                FROM messages
                WHERE chat_id = ?
                ORDER BY id ASC
                """,
                is_pg,
            ),
            (chat_id,),
        ).fetchall()
    messages_out = []
    for r in rows:
        item = dict(r)
        raw_sources = item.pop("sources_json", None)
        try:
            item["sources"] = json.loads(raw_sources) if raw_sources else []
        except json.JSONDecodeError:
            item["sources"] = []
        item["searched_web"] = bool(item["sources"])
        messages_out.append(item)
    return messages_out


def rename_chat_row(chat_id: str, new_title: str, owner_token: str | None = None) -> dict | None:
    """Rename a saved chat and return the updated row."""
    clean_title = new_title.strip()[:80]
    with _write_db() as (conn, is_pg):
        if owner_token is not None:
            conn.execute(
                _sql("UPDATE chats SET title = ? WHERE id = ? AND owner_token = ?", is_pg),
                (clean_title, chat_id, owner_token),
            )
        else:
            conn.execute(
                _sql("UPDATE chats SET title = ? WHERE id = ?", is_pg),
                (clean_title, chat_id),
            )
    return get_chat_row(chat_id, owner_token=owner_token)


def delete_chat_row(chat_id: str, owner_token: str | None = None) -> bool:
    """Delete a chat session, its messages, and its LangGraph thread state."""
    with _write_db() as (conn, is_pg):
        if owner_token is not None:
            owned = conn.execute(
                _sql("SELECT 1 FROM chats WHERE id = ? AND owner_token = ?", is_pg),
                (chat_id, owner_token),
            ).fetchone()
            if not owned:
                return False
        conn.execute(_sql("DELETE FROM messages WHERE chat_id = ?", is_pg), (chat_id,))
        if not is_pg:
            conn.execute("DELETE FROM agent_writes WHERE thread_id = ?", (chat_id,))
            conn.execute("DELETE FROM agent_threads WHERE thread_id = ?", (chat_id,))
        conn.execute(_sql("DELETE FROM chats WHERE id = ?", is_pg), (chat_id,))
        return True


def save_message_row(
    chat_id: str,
    role: str,
    content: str,
    attachment_info: str | None = None,
    sources: list[dict[str, str]] | None = None,
) -> int:
    """Insert a message into storage and update the parent chat's updated_at."""
    now = utc_now()
    sources_json = json.dumps(sources, ensure_ascii=False) if sources else None
    with _write_db() as (conn, is_pg):
        if is_pg:
            row = conn.execute(
                """
                INSERT INTO messages (chat_id, role, content, attachment_info, sources_json, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (chat_id, role, content, attachment_info, sources_json, now),
            ).fetchone()
            msg_id = int(row["id"])
        else:
            cur = conn.execute(
                """
                INSERT INTO messages (chat_id, role, content, attachment_info, sources_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chat_id, role, content, attachment_info, sources_json, now),
            )
            msg_id = int(cur.lastrowid)
        conn.execute(_sql("UPDATE chats SET updated_at = ? WHERE id = ?", is_pg), (now, chat_id))
        return msg_id


def get_chat_message_count(chat_id: str) -> int:
    """Return total message count for a chat thread."""
    with _read_db() as (conn, is_pg):
        row = conn.execute(
            _sql("SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ?", is_pg),
            (chat_id,),
        ).fetchone()
    return int(row["cnt"] if isinstance(row, dict) else row[0]) if row else 0


def get_last_assistant_message_id(chat_id: str) -> int | None:
    """Return the latest assistant message ID for retry lookups."""
    with _read_db() as (conn, is_pg):
        row = conn.execute(
            _sql(
                "SELECT id FROM messages WHERE chat_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                is_pg,
            ),
            (chat_id,),
        ).fetchone()
    return int(row["id"] if isinstance(row, dict) else row[0]) if row else None


def truncate_text(text: str, max_chars: int = CONTEXT_MESSAGE_MAX_CHARS) -> str:
    """Truncate prior history messages to keep multi-turn LLM calls fast."""
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "..."


def get_context_before_message(
    chat_id: str,
    target_message_id: int | None,
    limit: int = CONTEXT_HISTORY_LIMIT,
    max_chars: int = CONTEXT_MESSAGE_MAX_CHARS,
) -> list[dict[str, str]]:
    """Return up to `limit` prior messages in chronological (id ASC) order, truncated for speed."""
    with _read_db() as (conn, is_pg):
        if target_message_id is not None:
            rows = conn.execute(
                _sql(
                    """
                    SELECT role, content
                    FROM (
                        SELECT id, role, content
                        FROM messages
                        WHERE chat_id = ? AND id < ?
                        ORDER BY id DESC
                        LIMIT ?
                    ) sub
                    ORDER BY id ASC
                    """,
                    is_pg,
                ),
                (chat_id, target_message_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                _sql(
                    """
                    SELECT role, content
                    FROM (
                        SELECT id, role, content
                        FROM messages
                        WHERE chat_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    ) sub
                    ORDER BY id ASC
                    """,
                    is_pg,
                ),
                (chat_id, limit),
            ).fetchall()
    return [
        {"role": r["role"], "content": truncate_text(r["content"], max_chars)}
        for r in rows
    ]


def replace_assistant_message(
    chat_id: str,
    new_content: str,
    target_message_id: int | None = None,
    sources: list[dict[str, str]] | None = None,
) -> int:
    """Replace an existing assistant message instead of creating duplicates."""
    now = utc_now()
    sources_json = json.dumps(sources, ensure_ascii=False) if sources else None
    with _write_db() as (conn, is_pg):
        if target_message_id is None:
            row = conn.execute(
                _sql(
                    """
                    SELECT id FROM messages
                    WHERE chat_id = ? AND role = 'assistant'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    is_pg,
                ),
                (chat_id,),
            ).fetchone()
            target_message_id = int(row["id"]) if row else None

        if target_message_id is not None:
            conn.execute(
                _sql(
                    """
                    UPDATE messages
                    SET content = ?, sources_json = ?, created_at = ?
                    WHERE id = ? AND chat_id = ?
                    """,
                    is_pg,
                ),
                (new_content, sources_json, now, target_message_id, chat_id),
            )
            conn.execute(_sql("UPDATE chats SET updated_at = ? WHERE id = ?", is_pg), (now, chat_id))
            return target_message_id

    return save_message_row(chat_id, "assistant", new_content, sources=sources)


def log_tool_execution(
    chat_id: str | None,
    thread_id: str | None,
    tool_name: str,
    args: dict[str, Any],
    result_text: str,
    status: str,
) -> None:
    """Persist a tool invocation record."""
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql(
                """
                INSERT INTO tool_logs (chat_id, thread_id, tool_name, args_json, result_text, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                is_pg,
            ),
            (
                chat_id,
                thread_id,
                tool_name,
                json.dumps(args, ensure_ascii=False),
                result_text[:4000],
                status,
                utc_now(),
            ),
        )


def record_approval_request(
    approval_id: str,
    chat_id: str | None,
    thread_id: str | None,
    tool_name: str,
    args: dict[str, Any],
    reason: str,
) -> None:
    """Save a pending HITL approval request."""
    with _write_db() as (conn, is_pg):
        if is_pg:
            conn.execute(
                """
                INSERT INTO approval_history
                (approval_id, chat_id, thread_id, tool_name, args_json, reason, decision, created_at, decided_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, NULL)
                ON CONFLICT(approval_id) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    thread_id = excluded.thread_id,
                    tool_name = excluded.tool_name,
                    args_json = excluded.args_json,
                    reason = excluded.reason,
                    decision = 'pending',
                    created_at = excluded.created_at,
                    decided_at = NULL
                """,
                (
                    approval_id,
                    chat_id,
                    thread_id,
                    tool_name,
                    json.dumps(args, ensure_ascii=False),
                    reason,
                    utc_now(),
                ),
            )
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO approval_history
                (approval_id, chat_id, thread_id, tool_name, args_json, reason, decision, created_at, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (
                    approval_id,
                    chat_id,
                    thread_id,
                    tool_name,
                    json.dumps(args, ensure_ascii=False),
                    reason,
                    utc_now(),
                ),
            )


def record_approval_decision(approval_id: str, decision: str) -> None:
    """Update a pending HITL approval record with 'approved' or 'rejected'."""
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql("UPDATE approval_history SET decision = ?, decided_at = ? WHERE approval_id = ?", is_pg),
            (decision, utc_now(), approval_id),
        )


def set_user_preference(key: str, value: str) -> None:
    """Persist a cross-chat user preference or fact."""
    clean_key = (key or "").strip()[:100]
    if not clean_key:
        return
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql(
                """
                INSERT INTO user_preferences (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                is_pg,
            ),
            (clean_key, str(value)[:1000], utc_now()),
        )


def get_all_user_preferences() -> dict[str, str]:
    """Return all stored user preferences."""
    with _read_db() as (conn, _is_pg):
        rows = conn.execute(
            "SELECT key, value FROM user_preferences ORDER BY updated_at DESC"
        ).fetchall()
    return {r["key"]: r["value"] for r in rows}


def create_reminder_row(reminder_id: str, message: str, run_at_iso: str) -> dict[str, Any]:
    """Persist a scheduled reminder."""
    now = utc_now()
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql(
                """
                INSERT INTO scheduled_reminders (id, message, run_at, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                """,
                is_pg,
            ),
            (reminder_id, message.strip()[:500], run_at_iso, now),
        )
    return {
        "id": reminder_id,
        "message": message.strip()[:500],
        "run_at": run_at_iso,
        "status": "pending",
        "created_at": now,
    }


def list_reminders(status: str | None = "pending") -> list[dict[str, Any]]:
    """Return scheduled reminders optionally filtered by status."""
    with _read_db() as (conn, is_pg):
        if status:
            rows = conn.execute(
                _sql(
                    "SELECT id, message, run_at, status, created_at, fired_at FROM scheduled_reminders WHERE status = ? ORDER BY run_at ASC",
                    is_pg,
                ),
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, message, run_at, status, created_at, fired_at FROM scheduled_reminders ORDER BY run_at DESC LIMIT 50"
            ).fetchall()
    return [dict(r) for r in rows]


def mark_reminder_status(reminder_id: str, status: str) -> None:
    """Update a reminder status (e.g., fired or cancelled)."""
    with _write_db() as (conn, is_pg):
        conn.execute(
            _sql("UPDATE scheduled_reminders SET status = ?, fired_at = ? WHERE id = ?", is_pg),
            (status, utc_now(), reminder_id),
        )


class SQLiteCheckpointSaver(BaseCheckpointSaver):
    """Lightweight LangGraph BaseCheckpointSaver backed by spark_history.db with serialized writes."""

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        configurable = config.get("configurable", {})
        thread_id = str(configurable.get("thread_id", ""))
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        checkpoint_id = get_checkpoint_id(config)
        if not thread_id:
            return None

        conn = get_db()
        try:
            if checkpoint_id:
                row = conn.execute(
                    """
                    SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                           type, checkpoint, metadata
                    FROM agent_threads
                    WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?
                    """,
                    (thread_id, checkpoint_ns, checkpoint_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                           type, checkpoint, metadata
                    FROM agent_threads
                    WHERE thread_id = ? AND checkpoint_ns = ?
                    ORDER BY created_at DESC, checkpoint_id DESC
                    LIMIT 1
                    """,
                    (thread_id, checkpoint_ns),
                ).fetchone()

            if not row:
                return None

            cid = row["checkpoint_id"]
            write_rows = conn.execute(
                """
                SELECT task_id, channel, type, value
                FROM agent_writes
                WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?
                ORDER BY task_id, idx ASC
                """,
                (thread_id, checkpoint_ns, cid),
            ).fetchall()
        finally:
            conn.close()

        checkpoint: Checkpoint = self.serde.loads_typed((row["type"], row["checkpoint"]))
        try:
            metadata: CheckpointMetadata = self.serde.loads_typed(("json", row["metadata"]))
        except Exception:
            metadata = self.serde.loads_typed(("msgpack", row["metadata"]))
        pending_writes = [
            (
                w["task_id"],
                w["channel"],
                self.serde.loads_typed((w["type"], w["value"])),
            )
            for w in write_rows
        ]
        parent_config: RunnableConfig | None = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": row["parent_checkpoint_id"],
                }
            }
            if row["parent_checkpoint_id"]
            else None
        )
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": cid,
                }
            },
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        configurable = config.get("configurable", {})
        thread_id = str(configurable.get("thread_id", ""))
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        parent_checkpoint_id = configurable.get("checkpoint_id")
        checkpoint_id = checkpoint["id"]

        ckpt_type, ckpt_bytes = self.serde.dumps_typed(checkpoint)
        meta_bytes = json.dumps(metadata, default=str).encode("utf-8")

        with _write_db() as (conn, _is_pg):
            conn.execute(
                """
                INSERT OR REPLACE INTO agent_threads
                (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    checkpoint_ns,
                    checkpoint_id,
                    parent_checkpoint_id,
                    ckpt_type,
                    ckpt_bytes,
                    meta_bytes,
                    utc_now(),
                ),
            )

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        configurable = config.get("configurable", {})
        thread_id = str(configurable.get("thread_id", ""))
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        checkpoint_id = str(configurable.get("checkpoint_id", ""))

        with _write_db() as (conn, _is_pg):
            for idx, (channel, value) in enumerate(writes):
                val_type, val_bytes = self.serde.dumps_typed(value)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO agent_writes
                    (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value, task_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread_id,
                        checkpoint_ns,
                        checkpoint_id,
                        task_id,
                        idx,
                        channel,
                        val_type,
                        val_bytes,
                        task_path,
                    ),
                )

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        if not config:
            return
        configurable = config.get("configurable", {})
        thread_id = str(configurable.get("thread_id", ""))
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        conn = get_db()
        try:
            query = """
                SELECT checkpoint_id FROM agent_threads
                WHERE thread_id = ? AND checkpoint_ns = ?
                ORDER BY created_at DESC, checkpoint_id DESC
            """
            params: list[Any] = [thread_id, checkpoint_ns]
            if limit is not None:
                query += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(query, params).fetchall()
        finally:
            conn.close()

        for r in rows:
            tup = self.get_tuple(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": r["checkpoint_id"],
                    }
                }
            )
            if tup is not None:
                yield tup


def get_checkpoint_saver() -> BaseCheckpointSaver:
    """Return PostgresSaver when DATABASE_URL points to PostgreSQL, else SQLiteCheckpointSaver."""
    global _PG_SAVER
    if not is_postgres_enabled():
        return SQLiteCheckpointSaver()
    with _PG_POOL_LOCK:
        if _PG_SAVER is not None:
            return _PG_SAVER
        from langgraph.checkpoint.postgres import PostgresSaver

        _PG_SAVER = PostgresSaver(_get_pg_pool())
        _PG_SAVER.setup()
        return _PG_SAVER
