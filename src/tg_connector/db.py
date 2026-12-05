"""SQLite storage: the single source of truth for sync state.

Guarantees this module provides (and tests prove):

1. Idempotent writes: a message is identified by (chat_id, message_id). Saving
   it again is a no-op (`ON CONFLICT DO NOTHING`), so re-fetching never duplicates.
2. Atomic progress: a batch of messages and the per-chat cursor are written in
   ONE transaction. Either both land or neither does, so the cursor can never
   point past a message that was not stored.
3. Monotonic cursor: the cursor only moves forward (MAX(old, new)).
4. One summary per (chat_id, day): enforced by the primary key; re-summarizing
   overwrites (upsert) instead of adding a row.
5. Single runner: a lease-style lock row with an expiry, so concurrent syncs
   are refused and a crashed holder cannot block sync forever.

The DB holds message text, so the file is created with mode 600.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .models import DailySummary, DayToSummarize, StoredMessage

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id     INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    username    TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    date_utc     TEXT NOT NULL,
    local_day    TEXT NOT NULL,
    sender_id    INTEGER,
    sender_name  TEXT,
    text         TEXT NOT NULL,
    is_outgoing  INTEGER NOT NULL DEFAULT 0,
    reply_to_id  INTEGER,
    media_type   TEXT,
    is_service   INTEGER NOT NULL DEFAULT 0,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_day ON messages (chat_id, local_day);

CREATE TABLE IF NOT EXISTS sync_state (
    chat_id          INTEGER PRIMARY KEY,
    last_message_id  INTEGER NOT NULL,
    last_synced_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summaries (
    chat_id                 INTEGER NOT NULL,
    day                     TEXT NOT NULL,
    summary_json            TEXT NOT NULL,
    is_empty                INTEGER NOT NULL,
    is_final                INTEGER NOT NULL,
    covered_max_message_id  INTEGER NOT NULL,
    message_count           INTEGER NOT NULL,
    model                   TEXT NOT NULL,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    PRIMARY KEY (chat_id, day)
);

CREATE TABLE IF NOT EXISTS locks (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  REAL NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        is_memory = str(path) == ":memory:"
        if not is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                # Create the file owner-only before SQLite writes anything into it.
                fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
                os.close(fd)
            self.path.chmod(0o600)
        # isolation_level=None: we manage transactions explicitly (BEGIN IMMEDIATE).
        self.conn = sqlite3.connect(str(path), isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 10000")
        if not is_memory:
            self.conn.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    # ---------------------------------------------------------------- infra

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Write transaction. IMMEDIATE takes the write lock up front, so two
        processes can't interleave read-then-write sequences."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"DB schema v{version} is newer than this code (v{SCHEMA_VERSION})"
            )
        if version < SCHEMA_VERSION:
            with self.transaction() as c:
                # executescript() would COMMIT implicitly; run statements one by
                # one so the whole migration stays in this transaction.
                for stmt in filter(None, (s.strip() for s in _SCHEMA.split(";"))):
                    c.execute(stmt)
                c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ---------------------------------------------------------------- chats

    def upsert_chat(self, chat_id: int, kind: str, title: str, username: str | None) -> None:
        with self.transaction() as c:
            c.execute(
                """INSERT INTO chats (chat_id, kind, title, username, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (chat_id) DO UPDATE SET
                     kind = excluded.kind, title = excluded.title,
                     username = excluded.username, updated_at = excluded.updated_at""",
                (chat_id, kind, title, username, _now_iso()),
            )

    def get_chat(self, chat_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()

    # ------------------------------------------------------------- messages

    def get_cursor(self, chat_id: int) -> int | None:
        row = self.conn.execute(
            "SELECT last_message_id FROM sync_state WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return row[0] if row else None

    def save_batch(
        self, chat_id: int, messages: Iterable[StoredMessage], cursor_to: int | None = None
    ) -> int:
        """Store messages and advance the chat cursor atomically.

        `cursor_to` lets the caller move the cursor past ids that were seen but
        intentionally not stored (none today, but keeps the contract explicit).
        Defaults to the highest message id in the batch.

        Returns the number of NEW rows (duplicates are silently skipped).
        """
        msgs = list(messages)
        for m in msgs:
            if m.chat_id != chat_id:
                raise ValueError(f"message {m.message_id} belongs to chat {m.chat_id}")
        new_cursor = max([m.message_id for m in msgs] + ([cursor_to] if cursor_to else []),
                         default=None)
        fetched_at = _now_iso()
        with self.transaction() as c:
            before = c.total_changes
            c.executemany(
                # NOT "INSERT OR IGNORE": that also swallows NOT NULL/CHECK
                # failures, silently dropping a row while the cursor moves past
                # it (a gap). ON CONFLICT on the key skips only true duplicates;
                # any other error aborts the whole batch.
                """INSERT INTO messages
                   (chat_id, message_id, date_utc, local_day, sender_id, sender_name, text,
                    is_outgoing, reply_to_id, media_type, is_service, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (chat_id, message_id) DO NOTHING""",
                [
                    (
                        m.chat_id, m.message_id, m.date_utc.astimezone(UTC).isoformat(),
                        m.local_day, m.sender_id, m.sender_name, m.text, int(m.is_outgoing),
                        m.reply_to_id, m.media_type, int(m.is_service), fetched_at,
                    )
                    for m in msgs
                ],
            )
            inserted = c.total_changes - before
            if new_cursor is not None:
                c.execute(
                    """INSERT INTO sync_state (chat_id, last_message_id, last_synced_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT (chat_id) DO UPDATE SET
                         last_message_id = MAX(sync_state.last_message_id,
                                               excluded.last_message_id),
                         last_synced_at = excluded.last_synced_at""",
                    (chat_id, new_cursor, fetched_at),
                )
        return inserted

    def touch_sync(self, chat_id: int, initial_cursor: int = 0) -> None:
        """Record a sync with no new messages (creates the cursor if missing)."""
        with self.transaction() as c:
            c.execute(
                """INSERT INTO sync_state (chat_id, last_message_id, last_synced_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT (chat_id) DO UPDATE SET last_synced_at = excluded.last_synced_at""",
                (chat_id, initial_cursor, _now_iso()),
            )

    def count_messages(self, chat_id: int | None = None) -> int:
        if chat_id is None:
            return self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        return self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)
        ).fetchone()[0]

    def sync_overview(self) -> list[sqlite3.Row]:
        """Per chat: title, cursor, last sync time, stored message count."""
        return self.conn.execute(
            """SELECT c.chat_id, c.kind, c.title, s.last_message_id, s.last_synced_at,
                      (SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.chat_id) AS n
               FROM chats c LEFT JOIN sync_state s ON s.chat_id = c.chat_id
               ORDER BY c.title"""
        ).fetchall()

    def integrity_report(self) -> dict:
        """Local consistency checks used by `tg-connector verify` and the demo.

        - duplicate_messages: rows sharing (chat_id, message_id); must be 0
          (also enforced by the primary key)
        - duplicate_summaries: rows sharing (chat_id, day); must be 0
        - cursor_behind_data: chats whose cursor is below a stored message id;
          must be empty (cursor and batch are committed together)
        """
        c = self.conn
        dup_msgs = c.execute(
            "SELECT COUNT(*) - COUNT(DISTINCT chat_id || ':' || message_id) FROM messages"
        ).fetchone()[0]
        dup_sums = c.execute(
            "SELECT COUNT(*) - COUNT(DISTINCT chat_id || ':' || day) FROM daily_summaries"
        ).fetchone()[0]
        behind = [
            dict(r) for r in c.execute(
                """SELECT m.chat_id, MAX(m.message_id) AS max_stored, s.last_message_id AS cursor
                   FROM messages m JOIN sync_state s ON s.chat_id = m.chat_id
                   GROUP BY m.chat_id HAVING MAX(m.message_id) > s.last_message_id"""
            )
        ]
        return {
            "messages": c.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "summaries": c.execute("SELECT COUNT(*) FROM daily_summaries").fetchone()[0],
            "duplicate_messages": dup_msgs,
            "duplicate_summaries": dup_sums,
            "cursor_behind_data": behind,
        }

    def messages_for_day(self, chat_id: int, day: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM messages WHERE chat_id = ? AND local_day = ?
               ORDER BY message_id""",
            (chat_id, day),
        ).fetchall()

    # ------------------------------------------------------------ summaries

    def days_needing_summary(self, today: str, chat_id: int | None = None) -> list[DayToSummarize]:
        """Days whose summary is missing, outdated, or still a draft for a day
        that has since ended.

        - no summary row                                → never summarized
        - max(message_id) > covered_max_message_id      → new messages arrived
        - is_final = 0 and day < today                  → draft day is over, finalize
        """
        sql = """
            SELECT m.chat_id, m.local_day AS day,
                   MAX(m.message_id) AS max_id, COUNT(*) AS n
            FROM messages m
            LEFT JOIN daily_summaries s
                   ON s.chat_id = m.chat_id AND s.day = m.local_day
            {where}
            GROUP BY m.chat_id, m.local_day
            HAVING MAX(s.day) IS NULL
                OR MAX(m.message_id) > MAX(s.covered_max_message_id)
                OR (MAX(s.is_final) = 0 AND m.local_day < :today)
            ORDER BY m.chat_id, m.local_day
        """
        params: dict[str, object] = {"today": today}
        where = ""
        if chat_id is not None:
            where = "WHERE m.chat_id = :chat_id"
            params["chat_id"] = chat_id
        rows = self.conn.execute(sql.format(where=where), params).fetchall()
        return [DayToSummarize(r["chat_id"], r["day"], r["max_id"], r["n"]) for r in rows]

    def upsert_summary(self, s: DailySummary) -> None:
        now = _now_iso()
        with self.transaction() as c:
            c.execute(
                """INSERT INTO daily_summaries
                   (chat_id, day, summary_json, is_empty, is_final, covered_max_message_id,
                    message_count, model, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (chat_id, day) DO UPDATE SET
                     summary_json = excluded.summary_json,
                     is_empty = excluded.is_empty,
                     is_final = excluded.is_final,
                     covered_max_message_id = excluded.covered_max_message_id,
                     message_count = excluded.message_count,
                     model = excluded.model,
                     updated_at = excluded.updated_at
                   -- never let a stale writer replace a summary that saw more messages
                   WHERE excluded.covered_max_message_id >= daily_summaries.covered_max_message_id
                """,
                (
                    s.chat_id, s.day, s.summary_json, int(s.is_empty), int(s.is_final),
                    s.covered_max_message_id, s.message_count, s.model, now, now,
                ),
            )

    def get_summary(self, chat_id: int, day: str) -> DailySummary | None:
        rows = self._summaries("WHERE chat_id = ? AND day = ?", [chat_id, day])
        return rows[0] if rows else None

    def mark_final(self, chat_id: int, day: str, covered_max_message_id: int) -> bool:
        """Turn a draft into a final summary WITHOUT re-summarizing.

        Only applies if the draft already covers every message of that day,
        so no LLM call is needed. Returns True if a row was updated.
        """
        with self.transaction() as c:
            cur = c.execute(
                """UPDATE daily_summaries SET is_final = 1, updated_at = ?
                   WHERE chat_id = ? AND day = ? AND is_final = 0
                     AND covered_max_message_id >= ?""",
                (_now_iso(), chat_id, day, covered_max_message_id),
            )
            return cur.rowcount == 1

    def get_summaries(
        self,
        chat_id: int | None = None,
        day_from: str | None = None,
        day_to: str | None = None,
        include_empty: bool = False,
    ) -> list[DailySummary]:
        clauses: list[str] = []
        params: list = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if day_from:
            clauses.append("day >= ?")
            params.append(day_from)
        if day_to:
            clauses.append("day <= ?")
            params.append(day_to)
        if not include_empty:
            clauses.append("is_empty = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._summaries(where, params)

    def _summaries(self, where: str, params: list) -> list[DailySummary]:
        rows = self.conn.execute(
            f"SELECT * FROM daily_summaries {where} ORDER BY day, chat_id", params
        ).fetchall()
        return [
            DailySummary(
                chat_id=r["chat_id"], day=r["day"], summary_json=r["summary_json"],
                is_empty=bool(r["is_empty"]), is_final=bool(r["is_final"]),
                covered_max_message_id=r["covered_max_message_id"],
                message_count=r["message_count"], model=r["model"],
                updated_at=datetime.fromisoformat(r["updated_at"]),
            )
            for r in rows
        ]

    # ---------------------------------------------------------------- locks

    def acquire_lock(self, name: str, owner: str, ttl_seconds: float,
                     now: float | None = None) -> bool:
        """Take (or renew) a named lease. False if someone else holds a live one."""
        now = time.time() if now is None else now
        with self.transaction() as c:
            c.execute("DELETE FROM locks WHERE name = ? AND expires_at <= ?", (name, now))
            row = c.execute("SELECT owner FROM locks WHERE name = ?", (name,)).fetchone()
            if row is not None and row["owner"] != owner:
                return False
            c.execute(
                """INSERT INTO locks (name, owner, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT (name) DO UPDATE SET expires_at = excluded.expires_at""",
                (name, owner, now + ttl_seconds),
            )
            return True

    def release_lock(self, name: str, owner: str) -> None:
        with self.transaction() as c:
            c.execute("DELETE FROM locks WHERE name = ? AND owner = ?", (name, owner))

    def lock_holder(self, name: str, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        row = self.conn.execute(
            "SELECT owner FROM locks WHERE name = ? AND expires_at > ?", (name, now)
        ).fetchone()
        return row["owner"] if row else None
