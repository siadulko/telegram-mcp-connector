"""End-to-end ingest guarantees against a fake Telegram."""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from telethon.tl import types

from tg_connector.config import Secret, Settings
from tg_connector.db import Database
from tg_connector.ingest import BATCH_SIZE, LOCK_NAME, select_chats, sync_once
from tg_connector.models import StoredMessage
from tg_connector.telegram import TELEGRAM_SERVICE_USER_ID, ChatInfo, to_stored

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
TEAM = ChatInfo(-1001, "supergroup", "Team", "team_chat", 0)
ANN = ChatInfo(42, "dm", "Ann", None, 0)
NEWS = ChatInfo(-1002, "channel", "News", "news", 0)
BOT = ChatInfo(77, "bot", "Bot", "some_bot", 0)
SERVICE = ChatInfo(TELEGRAM_SERVICE_USER_ID, "dm", "Telegram", None, 0)


def settings(tmp_path, **kw) -> Settings:
    base = {
        "tg_api_id": 1, "tg_api_hash": Secret("h"), "tg_phone": Secret(""),
        "tg_session_path": tmp_path / "s.session", "anthropic_api_key": Secret(""),
        "anthropic_model": "m", "db_path": tmp_path / "db.sqlite",
        "initial_backfill_days": 7, "summary_timezone": ZoneInfo("Europe/Kyiv"),
    }
    return Settings(**(base | kw))


def m(chat_id: int, mid: int, when: datetime, text: str = "hello") -> StoredMessage:
    return StoredMessage(chat_id=chat_id, message_id=mid, date_utc=when,
                         local_day=when.date().isoformat(), sender_id=1,
                         sender_name="Ann", text=text)


class FakeSource:
    """In-memory Telegram. Records calls so tests can check what was asked."""

    def __init__(self, chats: list[ChatInfo]):
        self.chats = chats
        self.history: dict[int, list[StoredMessage]] = {c.id: [] for c in chats}
        self.fail_after: dict[int, int] = {}  # chat_id -> raise after yielding N
        self.gate: asyncio.Event | None = None  # block inside iteration
        self.calls: list[tuple[int, int | None, datetime | None]] = []

    def add(self, chat_id: int, count: int, start: datetime, step=timedelta(minutes=1)):
        hist = self.history[chat_id]
        next_id = hist[-1].message_id + 1 if hist else 1
        for i in range(count):
            hist.append(m(chat_id, next_id + i, start + i * step))

    async def list_chats(self):
        return list(self.chats)

    async def latest_message_id(self, chat_id):
        hist = self.history[chat_id]
        return hist[-1].message_id if hist else 0

    async def iter_messages(self, chat_id, *, min_id, since):
        self.calls.append((chat_id, min_id, since))
        yielded = 0
        for msg in self.history[chat_id]:
            if min_id is not None and msg.message_id <= min_id:
                continue
            if min_id is None and since is not None and msg.date_utc <= since:
                continue
            if self.gate is not None:
                await self.gate.wait()
            if chat_id in self.fail_after and yielded >= self.fail_after[chat_id]:
                raise ConnectionError("network dropped")
            yielded += 1
            yield msg


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "db.sqlite")
    yield d
    d.close()


# ---------------------------------------------------------------- basics


async def test_first_sync_respects_backfill_window(db, tmp_path):
    src = FakeSource([TEAM])
    src.add(TEAM.id, 5, NOW - timedelta(days=30))  # too old
    src.add(TEAM.id, 3, NOW - timedelta(days=1))  # inside 7-day window
    r = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert r.status == "ok"
    assert r.chats[0].first_sync and r.chats[0].new_messages == 3
    assert db.count_messages(TEAM.id) == 3
    assert db.get_cursor(TEAM.id) == 8


async def test_rerun_without_new_messages_adds_nothing(db, tmp_path):
    src = FakeSource([TEAM])
    src.add(TEAM.id, 10, NOW - timedelta(hours=5))
    await sync_once(db, src, settings(tmp_path), now=NOW)
    r = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert r.total_new == 0
    assert db.count_messages(TEAM.id) == 10
    assert src.calls[-1] == (TEAM.id, 10, None)  # asked only for ids > 10


async def test_only_new_messages_are_fetched(db, tmp_path):
    src = FakeSource([TEAM])
    src.add(TEAM.id, 10, NOW - timedelta(hours=5))
    await sync_once(db, src, settings(tmp_path), now=NOW)
    src.add(TEAM.id, 4, NOW + timedelta(hours=1))
    r = await sync_once(db, src, settings(tmp_path), now=NOW + timedelta(hours=2))
    assert r.total_new == 4
    assert db.count_messages(TEAM.id) == 14
    assert db.get_cursor(TEAM.id) == 14


async def test_missed_runs_lose_nothing(db, tmp_path):
    """Days without a sync: the next run simply fetches everything since the cursor."""
    src = FakeSource([TEAM])
    src.add(TEAM.id, 2, NOW - timedelta(hours=1))
    await sync_once(db, src, settings(tmp_path), now=NOW)
    src.add(TEAM.id, 500, NOW + timedelta(days=1))  # 10 days pass, no syncs, lots of traffic
    r = await sync_once(db, src, settings(tmp_path), now=NOW + timedelta(days=10))
    assert r.total_new == 500
    assert db.count_messages(TEAM.id) == 502


async def test_empty_window_anchors_cursor(db, tmp_path):
    """Quiet chat on first sync: cursor = newest id, so the window never 'slides'."""
    src = FakeSource([TEAM])
    src.add(TEAM.id, 5, NOW - timedelta(days=30))
    r = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert r.chats[0].new_messages == 0
    assert db.get_cursor(TEAM.id) == 5
    src.add(TEAM.id, 2, NOW + timedelta(days=3))
    await sync_once(db, src, settings(tmp_path), now=NOW + timedelta(days=40))
    assert db.count_messages(TEAM.id) == 2  # the 2 new ones, not the 5 old ones


# --------------------------------------------------------------- failures


async def test_crash_mid_chat_resumes_without_gaps_or_dupes(db, tmp_path):
    total = BATCH_SIZE * 2 + 30
    src = FakeSource([TEAM])
    src.add(TEAM.id, total, NOW - timedelta(hours=10), step=timedelta(seconds=10))
    src.fail_after[TEAM.id] = BATCH_SIZE + 50  # dies in the middle of batch #2

    r1 = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert r1.chats[0].error and "ConnectionError" in r1.chats[0].error
    # only fully committed batches are kept; cursor = last committed id
    assert db.count_messages(TEAM.id) == BATCH_SIZE
    assert db.get_cursor(TEAM.id) == BATCH_SIZE

    del src.fail_after[TEAM.id]
    r2 = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert r2.chats[0].error is None
    assert src.calls[-1][1] == BATCH_SIZE  # resumed right after the cursor
    assert db.count_messages(TEAM.id) == total
    ids = [r[0] for r in db.conn.execute(
        "SELECT message_id FROM messages WHERE chat_id = ? ORDER BY message_id", (TEAM.id,))]
    assert ids == list(range(1, total + 1))  # every id exactly once


async def test_one_broken_chat_does_not_block_others(db, tmp_path):
    src = FakeSource([TEAM, ANN])
    src.add(TEAM.id, 3, NOW - timedelta(hours=1))
    src.add(ANN.id, 3, NOW - timedelta(hours=1))
    src.fail_after[TEAM.id] = 0
    r = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert [c.chat_id for c in r.errors] == [TEAM.id]
    assert db.count_messages(ANN.id) == 3
    assert db.lock_holder(LOCK_NAME) is None  # lock released


# ------------------------------------------------------------ concurrency


async def test_concurrent_run_is_refused(tmp_path):
    """09:00 job and a manual sync at the same moment (two connections = two processes)."""
    path = tmp_path / "db.sqlite"
    db_a, db_b = Database(path), Database(path)
    src = FakeSource([TEAM])
    src.add(TEAM.id, 20, NOW - timedelta(hours=1))
    src.gate = asyncio.Event()  # run A will pause inside the fetch
    try:
        run_a = asyncio.create_task(sync_once(db_a, src, settings(tmp_path), now=NOW))
        await asyncio.sleep(0.01)  # let A take the lock
        r_b = await sync_once(db_b, src, settings(tmp_path), now=NOW)
        assert r_b.status == "already_running"
        assert r_b.lock_holder is not None
        src.gate.set()
        r_a = await run_a
        assert r_a.status == "ok" and r_a.total_new == 20
        assert db_a.count_messages(TEAM.id) == 20
        # after A finishes, a new run works and finds nothing new
        r_c = await sync_once(db_b, src, settings(tmp_path), now=NOW)
        assert r_c.status == "ok" and r_c.total_new == 0
    finally:
        db_a.close()
        db_b.close()


async def test_lock_released_even_if_listing_fails(db, tmp_path):
    class Broken(FakeSource):
        async def list_chats(self):
            raise ConnectionError("offline")

    with pytest.raises(ConnectionError):
        await sync_once(db, Broken([]), settings(tmp_path), now=NOW)
    assert db.lock_holder(LOCK_NAME) is None


# --------------------------------------------------------------- selection


def test_default_kinds_skip_channels_bots_and_service(tmp_path):
    sel = select_chats([TEAM, ANN, NEWS, BOT, SERVICE], settings(tmp_path))
    assert [c.id for c in sel.chats] == [TEAM.id, ANN.id]
    assert sel.unmatched == []
    assert sel.excluded == [(TELEGRAM_SERVICE_USER_ID, "Telegram service account")]


def test_sync_chats_by_id_and_username(tmp_path):
    s = settings(tmp_path, sync_chats=["42", "@NEWS", "team_chat", "@ghost"])
    sel = select_chats([TEAM, ANN, NEWS, BOT], s)
    assert {c.id for c in sel.chats} == {ANN.id, NEWS.id, TEAM.id}  # explicit list wins
    assert sel.unmatched == ["@ghost"]


def test_service_account_never_selected_even_explicitly(tmp_path):
    s = settings(tmp_path, sync_chats=[str(TELEGRAM_SERVICE_USER_ID)])
    sel = select_chats([SERVICE], s)
    assert sel.chats == []
    assert sel.unmatched == []  # it exists, it is excluded, not "not found"
    assert sel.excluded[0][0] == TELEGRAM_SERVICE_USER_ID


def test_only_filter(tmp_path):
    sel = select_chats([TEAM, ANN], settings(tmp_path), only=[ANN.id])
    assert [c.id for c in sel.chats] == [ANN.id]


def test_bank_chats_excluded_even_when_listed(tmp_path):
    mono = ChatInfo(501, "bot", "monobank", "monobank", 0)
    privat = ChatInfo(502, "dm", "ПриватБанк", None, 0)
    s = settings(tmp_path, sync_chats=["501", "502", "42"])
    sel = select_chats([mono, privat, ANN], s)
    assert [c.id for c in sel.chats] == [ANN.id]
    assert dict(sel.excluded) == {501: "bank: monobank", 502: "bank: PrivatBank"}
    assert sel.unmatched == []


async def test_excluded_chats_are_never_fetched(db, tmp_path):
    bank = ChatInfo(-1009, "supergroup", "Ощадбанк — клієнти", None, 0)
    src = FakeSource([TEAM, bank])
    src.add(TEAM.id, 2, NOW - timedelta(hours=1))
    src.add(bank.id, 2, NOW - timedelta(hours=1))
    r = await sync_once(db, src, settings(tmp_path), now=NOW)
    assert [c.chat_id for c in r.chats] == [TEAM.id]
    assert all(call[0] != bank.id for call in src.calls)
    assert db.count_messages(bank.id) == 0


# --------------------------------------------------------------- conversion


KYIV = ZoneInfo("Europe/Kyiv")


def test_to_stored_text_message():
    msg = types.Message(
        id=10, peer_id=types.PeerChannel(1), date=datetime(2026, 12, 3, 23, 30, tzinfo=UTC),
        message="Deploy at 10?", out=True,
        reply_to=types.MessageReplyHeader(reply_to_msg_id=7),
    )
    s = to_stored(msg, -1001, KYIV)
    assert s.message_id == 10 and s.chat_id == -1001
    assert s.text == "Deploy at 10?"
    assert s.is_outgoing and s.reply_to_id == 7
    assert s.local_day == "2026-12-04"  # 23:30 UTC is already the 4th in Kyiv
    assert not s.is_service and s.media_type is None


def test_to_stored_service_and_sticker():
    service = types.MessageService(
        id=11, peer_id=types.PeerChat(1), date=NOW,
        action=types.MessageActionChatAddUser(users=[5]),
    )
    assert to_stored(service, -5, KYIV).is_service

    doc = types.Document(
        id=1, access_hash=1, file_reference=b"", date=NOW, mime_type="image/webp",
        size=1, dc_id=1,
        attributes=[types.DocumentAttributeSticker(alt="👍", stickerset=types.InputStickerSetEmpty())],
    )
    sticker = types.Message(id=12, peer_id=types.PeerUser(1), date=NOW, message="",
                            media=types.MessageMediaDocument(document=doc))
    s = to_stored(sticker, 42, KYIV)
    assert s.media_type == "sticker" and s.text == ""
