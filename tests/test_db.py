"""Storage guarantees: no duplicates, no gaps, single runner, one summary per day."""

import sqlite3
import stat
from datetime import UTC, datetime, timedelta

import pytest

from tg_connector.db import SCHEMA_VERSION, Database
from tg_connector.models import DailySummary, StoredMessage

CHAT = -100500
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def msg(mid: int, day: str = "2026-12-01", chat: int = CHAT, text: str | None = "hi"):
    return StoredMessage(
        chat_id=chat, message_id=mid, date_utc=T0 + timedelta(minutes=mid),
        local_day=day, sender_id=1, sender_name="Ann", text=text,
    )


def summary(day: str, covered: int, final: bool = True, text: str = "{}", chat: int = CHAT):
    return DailySummary(
        chat_id=chat, day=day, summary_json=text, is_empty=False, is_final=final,
        covered_max_message_id=covered, message_count=1, model="test",
    )


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "data" / "test.db")
    yield d
    d.close()


# ------------------------------------------------------------------ schema


def test_reopen_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    Database(path).close()
    d = Database(path)
    assert d.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    d.close()


def test_db_file_is_owner_only(db):
    mode = stat.S_IMODE(db.path.stat().st_mode)
    assert mode == 0o600


# ------------------------------------------------------- no duplicates


def test_same_batch_twice_adds_nothing(db):
    assert db.save_batch(CHAT, [msg(1), msg(2), msg(3)]) == 3
    assert db.save_batch(CHAT, [msg(1), msg(2), msg(3)]) == 0
    assert db.count_messages(CHAT) == 3
    assert db.get_cursor(CHAT) == 3


def test_overlapping_batches(db):
    db.save_batch(CHAT, [msg(1), msg(2), msg(3)])
    # e.g. a crash after fetching but the next run re-fetches from an older cursor
    assert db.save_batch(CHAT, [msg(2), msg(3), msg(4), msg(5)]) == 2
    assert db.count_messages(CHAT) == 5
    assert db.get_cursor(CHAT) == 5


def test_cursor_never_moves_back(db):
    db.save_batch(CHAT, [msg(10)])
    db.save_batch(CHAT, [msg(4)])  # a late/older batch
    assert db.get_cursor(CHAT) == 10


def test_chats_are_independent(db):
    db.save_batch(CHAT, [msg(1), msg(2)])
    db.save_batch(42, [msg(1, chat=42)])  # same message_id, different chat
    assert db.count_messages() == 3
    assert db.get_cursor(CHAT) == 2
    assert db.get_cursor(42) == 1


def test_rejects_message_from_other_chat(db):
    with pytest.raises(ValueError):
        db.save_batch(CHAT, [msg(1, chat=42)])


# ----------------------------------------------------------- no gaps


def test_failed_batch_leaves_no_trace(db):
    db.save_batch(CHAT, [msg(1), msg(2)])
    # msg(4) has text=None -> NOT NULL violation in the middle of the batch
    with pytest.raises(sqlite3.IntegrityError):
        db.save_batch(CHAT, [msg(3), msg(4, text=None), msg(5)])
    # Nothing from the failed batch is stored AND the cursor did not move,
    # so the next run re-fetches 3..5 instead of skipping them.
    assert db.count_messages(CHAT) == 2
    assert db.get_cursor(CHAT) == 2


def test_empty_batch_keeps_cursor(db):
    db.save_batch(CHAT, [msg(1)])
    assert db.save_batch(CHAT, []) == 0
    assert db.get_cursor(CHAT) == 1


def test_touch_sync_creates_cursor_once(db):
    db.touch_sync(CHAT, initial_cursor=7)
    assert db.get_cursor(CHAT) == 7
    db.touch_sync(CHAT, initial_cursor=0)  # must not reset an existing cursor
    assert db.get_cursor(CHAT) == 7


# ----------------------------------------------------------- single runner


def test_lock_blocks_second_owner(db):
    assert db.acquire_lock("sync", "run-A", ttl_seconds=60, now=1000)
    assert not db.acquire_lock("sync", "run-B", ttl_seconds=60, now=1001)
    assert db.lock_holder("sync", now=1001) == "run-A"


def test_lock_renew_by_owner(db):
    assert db.acquire_lock("sync", "run-A", ttl_seconds=60, now=1000)
    assert db.acquire_lock("sync", "run-A", ttl_seconds=60, now=1050)  # renew
    assert not db.acquire_lock("sync", "run-B", ttl_seconds=60, now=1100)  # still live


def test_expired_lock_is_taken_over(db):
    # run-A crashed without releasing
    assert db.acquire_lock("sync", "run-A", ttl_seconds=60, now=1000)
    assert db.acquire_lock("sync", "run-B", ttl_seconds=60, now=1061)
    assert db.lock_holder("sync", now=1062) == "run-B"


def test_release_only_by_owner(db):
    db.acquire_lock("sync", "run-A", ttl_seconds=60, now=1000)
    db.release_lock("sync", "run-B")  # not the owner: no effect
    assert db.lock_holder("sync", now=1001) == "run-A"
    db.release_lock("sync", "run-A")
    assert db.acquire_lock("sync", "run-B", ttl_seconds=60, now=1002)


def test_lock_across_connections(tmp_path):
    """Two processes = two connections to the same file."""
    path = tmp_path / "shared.db"
    a, b = Database(path), Database(path)
    try:
        assert a.acquire_lock("sync", "proc-A", ttl_seconds=60)
        assert not b.acquire_lock("sync", "proc-B", ttl_seconds=60)
    finally:
        a.close()
        b.close()


# ------------------------------------------------------- summaries


def test_new_day_needs_summary(db):
    db.save_batch(CHAT, [msg(1, "2026-12-01"), msg(2, "2026-12-01"), msg(3, "2026-12-02")])
    days = db.days_needing_summary(today="2026-12-03")
    assert [(d.day, d.max_message_id, d.message_count) for d in days] == [
        ("2026-12-01", 2, 2),
        ("2026-12-02", 3, 1),
    ]


def test_summarized_day_is_not_repeated(db):
    db.save_batch(CHAT, [msg(1), msg(2)])
    db.upsert_summary(summary("2026-12-01", covered=2))
    assert db.days_needing_summary(today="2026-12-03") == []


def test_new_message_reopens_day(db):
    db.save_batch(CHAT, [msg(1), msg(2)])
    db.upsert_summary(summary("2026-12-01", covered=2))
    db.save_batch(CHAT, [msg(3)])  # arrives later for the same day
    days = db.days_needing_summary(today="2026-12-03")
    assert [(d.day, d.max_message_id) for d in days] == [("2026-12-01", 3)]


def test_draft_is_finalized_after_day_ends(db):
    db.save_batch(CHAT, [msg(1)])
    db.upsert_summary(summary("2026-12-01", covered=1, final=False))
    assert db.days_needing_summary(today="2026-12-01") == []  # still today: draft ok
    assert [d.day for d in db.days_needing_summary(today="2026-12-02")] == ["2026-12-01"]


def test_upsert_keeps_one_row_per_day(db):
    db.save_batch(CHAT, [msg(1), msg(2)])
    db.upsert_summary(summary("2026-12-01", covered=1, text='{"v":1}'))
    db.upsert_summary(summary("2026-12-01", covered=2, text='{"v":2}'))
    rows = db.get_summaries(chat_id=CHAT)
    assert len(rows) == 1
    assert rows[0].summary_json == '{"v":2}'


def test_stale_summary_does_not_overwrite_newer(db):
    db.upsert_summary(summary("2026-12-01", covered=5, text='{"v":"new"}'))
    db.upsert_summary(summary("2026-12-01", covered=3, text='{"v":"stale"}'))
    assert db.get_summaries(chat_id=CHAT)[0].summary_json == '{"v":"new"}'


def test_get_summaries_filters(db):
    db.upsert_summary(summary("2026-12-01", covered=1))
    db.upsert_summary(summary("2026-12-02", covered=2))
    db.upsert_summary(summary("2026-12-02", covered=1, chat=42))
    empty = DailySummary(CHAT, "2026-12-03", "{}", True, True, 3, 1, "test")
    db.upsert_summary(empty)

    assert [s.day for s in db.get_summaries(chat_id=CHAT)] == ["2026-12-01", "2026-12-02"]
    assert len(db.get_summaries(day_from="2026-12-02", day_to="2026-12-02")) == 2
    assert len(db.get_summaries(chat_id=CHAT, include_empty=True)) == 3
