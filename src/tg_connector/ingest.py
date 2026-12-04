"""Incremental ingest: Telegram -> SQLite, with no duplicates and no gaps.

Per chat:
  * first sync   - remember the newest message id (the "anchor"), then load the
                   last INITIAL_BACKFILL_DAYS. If that window is empty, the
                   cursor is set to the anchor, so later syncs never reach back
                   past the point where we started.
  * later syncs  - fetch only ids > cursor, oldest -> newest.
  * every batch  - messages + cursor are committed together (db.save_batch).
                   A crash mid-chat keeps everything committed so far; the
                   next run resumes from the last committed id.

Whole run:
  * a lease lock ("sync") makes concurrent runs (09:00 job + manual sync_now,
    double click, two processes) safe: the second one returns
    status="already_running" and touches nothing.
  * one failing chat is recorded and skipped; the others still sync.

No LLM calls here: ingest is free. Summaries are a separate stage.
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from .config import Settings
from .db import Database
from .exclusions import exclusion_reason
from .models import StoredMessage
from .telegram import ChatInfo

log = logging.getLogger(__name__)

LOCK_NAME = "sync"
LOCK_TTL_SECONDS = 300  # renewed after every batch; only matters if a run dies
BATCH_SIZE = 100


class MessageSource(Protocol):
    async def list_chats(self) -> list[ChatInfo]: ...

    async def latest_message_id(self, chat_id: int) -> int: ...

    def iter_messages(
        self, chat_id: int, *, min_id: int | None, since: datetime | None
    ) -> AsyncIterator[StoredMessage]: ...


class LockLostError(RuntimeError):
    """Our lease expired and someone else took it: stop writing."""


@dataclass
class ChatSyncResult:
    chat_id: int
    title: str
    new_messages: int = 0
    cursor: int | None = None
    first_sync: bool = False
    error: str | None = None


@dataclass
class SyncResult:
    status: Literal["ok", "already_running"]
    chats: list[ChatSyncResult] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)  # SYNC_CHATS entries not found
    excluded: list[tuple[int, str]] = field(default_factory=list)  # (chat_id, reason)
    lock_holder: str | None = None

    @property
    def total_new(self) -> int:
        return sum(c.new_messages for c in self.chats)

    @property
    def errors(self) -> list[ChatSyncResult]:
        return [c for c in self.chats if c.error]


def _norm(ref: str) -> str:
    return ref.strip().lstrip("@").lower()


@dataclass
class Selection:
    chats: list[ChatInfo]
    unmatched: list[str]  # SYNC_CHATS entries that match no dialog
    excluded: list[tuple[int, str]]  # (chat_id, reason) dropped by exclusions


def select_chats(
    chats: Iterable[ChatInfo], settings: Settings, only: Iterable[int] | None = None
) -> Selection:
    """Pick the chats to sync.

    SYNC_CHATS (ids or @usernames) wins over SYNC_KINDS. Excluded chats
    (Telegram service account, banks) are dropped even when listed explicitly.
    """
    pool: list[ChatInfo] = []
    excluded: list[tuple[int, str]] = []
    for c in chats:
        reason = exclusion_reason(c)
        if reason is None:
            pool.append(c)
        else:
            excluded.append((c.id, reason))
    excluded_ids = {cid for cid, _ in excluded}
    unmatched: list[str] = []
    if settings.sync_chats:
        by_id = {str(c.id): c for c in pool}
        by_name = {_norm(c.username): c for c in pool if c.username}
        picked: dict[int, ChatInfo] = {}
        for ref in settings.sync_chats:
            chat = by_id.get(ref.strip()) or by_name.get(_norm(ref))
            if chat is None:
                if not (ref.strip().lstrip("-").isdigit() and int(ref) in excluded_ids):
                    unmatched.append(ref)
            else:
                picked[chat.id] = chat
        selected = list(picked.values())
    else:
        selected = [c for c in pool if c.kind in settings.sync_kinds]
    if only is not None:
        wanted = set(only)
        selected = [c for c in selected if c.id in wanted]
    return Selection(selected, unmatched, excluded)


def make_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@contextmanager
def run_lock(db: Database, owner: str) -> Iterator[bool]:
    """Hold the single-runner lease for the block. Yields False if another
    run holds it (the block must then do nothing)."""
    if not db.acquire_lock(LOCK_NAME, owner, LOCK_TTL_SECONDS):
        log.info("skipped: already running (%s)", db.lock_holder(LOCK_NAME))
        yield False
        return
    try:
        yield True
    finally:
        db.release_lock(LOCK_NAME, owner)


def renew_lock(db: Database, owner: str) -> None:
    if not db.acquire_lock(LOCK_NAME, owner, LOCK_TTL_SECONDS):
        raise LockLostError("sync lock was taken over by another run")


async def sync_once(
    db: Database,
    source: MessageSource,
    settings: Settings,
    *,
    only: Iterable[int] | None = None,
    now: datetime | None = None,
    owner: str | None = None,
) -> SyncResult:
    """Ingest only, under its own lock (pipeline.run_pipeline adds summaries)."""
    owner = owner or make_owner()
    with run_lock(db, owner) as acquired:
        if not acquired:
            return SyncResult(status="already_running", lock_holder=db.lock_holder(LOCK_NAME))
        return await ingest(db, source, settings, owner=owner, only=only, now=now)


async def ingest(
    db: Database,
    source: MessageSource,
    settings: Settings,
    *,
    owner: str,
    only: Iterable[int] | None = None,
    now: datetime | None = None,
) -> SyncResult:
    """Fetch new messages. Caller must hold the run lock as `owner`."""
    now = now or datetime.now(UTC)
    result = SyncResult(status="ok")
    sel = select_chats(await source.list_chats(), settings, only)
    chats, result.unmatched, result.excluded = sel.chats, sel.unmatched, sel.excluded
    for name in result.unmatched:
        log.warning("SYNC_CHATS entry %r not found among your dialogs", name)
    for chat_id, reason in result.excluded:
        log.debug("chat %s excluded (%s)", chat_id, reason)
    log.info("sync started: %d chats (%d excluded)", len(chats), len(result.excluded))
    for chat in chats:
        db.upsert_chat(chat.id, chat.kind, chat.title, chat.username)
        result.chats.append(await _sync_chat(db, source, settings, chat, now, owner))
        renew_lock(db, owner)
    log.info("sync finished: %d new messages, %d errors",
             result.total_new, len(result.errors))
    return result


async def _sync_chat(
    db: Database,
    source: MessageSource,
    settings: Settings,
    chat: ChatInfo,
    now: datetime,
    owner: str,
) -> ChatSyncResult:
    res = ChatSyncResult(chat_id=chat.id, title=chat.title)
    cursor = db.get_cursor(chat.id)
    res.first_sync = cursor is None
    try:
        if res.first_sync:
            # Anchor BEFORE reading: anything newer will still be read below.
            anchor = await source.latest_message_id(chat.id)
            since = now - timedelta(days=settings.initial_backfill_days)
            messages = source.iter_messages(chat.id, min_id=None, since=since)
        else:
            anchor = 0
            messages = source.iter_messages(chat.id, min_id=cursor, since=None)

        batch: list[StoredMessage] = []
        async for m in messages:
            batch.append(m)
            if len(batch) >= BATCH_SIZE:
                res.new_messages += db.save_batch(chat.id, batch)
                batch = []
                renew_lock(db, owner)
        if batch:
            res.new_messages += db.save_batch(chat.id, batch)
        # Creates the cursor at the anchor if the backfill window was empty;
        # otherwise only refreshes last_synced_at.
        db.touch_sync(chat.id, initial_cursor=anchor)
    except LockLostError:
        raise
    except Exception as e:  # noqa: BLE001 - one broken chat must not stop the others
        log.error("chat %s failed: %s: %s", chat.id, type(e).__name__, e)
        res.error = f"{type(e).__name__}: {e}"
    res.cursor = db.get_cursor(chat.id)
    log.info("chat %s: +%d messages (cursor=%s%s)", chat.id, res.new_messages, res.cursor,
             ", first sync" if res.first_sync else "")
    return res
