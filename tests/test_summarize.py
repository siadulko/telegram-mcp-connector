"""Summary stage: every LLM call must be necessary, and none may be repeated."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tg_connector.config import Secret, Settings
from tg_connector.db import Database
from tg_connector.ingest import LOCK_NAME
from tg_connector.llm import SummaryError, SummaryOutput, Usage
from tg_connector.models import StoredMessage
from tg_connector.pipeline import run_pipeline
from tg_connector.summarize import NO_LLM_MODEL, summarize_pending

KYIV = ZoneInfo("Europe/Kyiv")
CHAT = -5001
# "Now" = 4 Dec 2026, 10:00 Kyiv. Yesterday = 3 Dec.
NOW = datetime(2026, 12, 4, 8, 0, tzinfo=UTC)
YESTERDAY, TODAY = "2026-12-03", "2026-12-04"


def settings(tmp_path) -> Settings:
    return Settings(
        tg_api_id=1, tg_api_hash=Secret("h"), tg_phone=Secret(""),
        tg_session_path=tmp_path / "s.session", anthropic_api_key=Secret("k"),
        anthropic_model="test-model", db_path=tmp_path / "db.sqlite",
        summary_timezone=KYIV,
    )


class FakeSummarizer:
    def __init__(self, work=True, fail_days=(), gate: asyncio.Event | None = None):
        self.calls: list[tuple[str, str, int]] = []
        self.work = work
        self.fail_days = set(fail_days)
        self.gate = gate

    async def summarize(self, chat_title, day, messages):
        if self.gate is not None:
            await self.gate.wait()
        self.calls.append((chat_title, day, len(messages)))
        if day in self.fail_days:
            raise SummaryError("boom")
        data = {"has_work_content": self.work, "headline": f"{day}: {len(messages)} msgs",
                "topics": [], "decisions": [], "action_items": [], "open_questions": [],
                "participants": []}
        return SummaryOutput(data=data, model="test-model",
                             usage=Usage(calls=1, input_tokens=100, output_tokens=20))


_next_id = iter(range(1, 10_000))


def add(db, day: str, *texts: str, hour: int = 10, chat: int = CHAT):
    base = datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=KYIV)
    msgs = [
        StoredMessage(chat_id=chat, message_id=next(_next_id), date_utc=base.astimezone(UTC)
                      + timedelta(minutes=i), local_day=day, sender_id=1, sender_name="Ann",
                      text=t)
        for i, t in enumerate(texts)
    ]
    db.save_batch(chat, msgs)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "db.sqlite")
    d.upsert_chat(CHAT, "group", "CRM project", None)
    yield d
    d.close()


async def run(db, llm, include_today=False, now=NOW):
    owner = "test"
    assert db.acquire_lock(LOCK_NAME, owner, 60)
    try:
        return await summarize_pending(db, llm, KYIV, owner=owner,
                                       include_today=include_today, now=now)
    finally:
        db.release_lock(LOCK_NAME, owner)


# ------------------------------------------------------------- core rules


async def test_finished_day_summarized_once(db):
    add(db, YESTERDAY, "Запуск CRM 15.12", "Хто готує імпорт?")
    llm = FakeSummarizer()
    r1 = await run(db, llm)
    assert r1.count("summarized") == 1 and len(llm.calls) == 1
    s = db.get_summary(CHAT, YESTERDAY)
    assert s.is_final and not s.is_empty and s.message_count == 2

    r2 = await run(db, llm)  # repeat run: nothing to do, no coins
    assert r2.outcomes == [] and len(llm.calls) == 1


async def test_today_skipped_by_default(db):
    add(db, TODAY, "Сьогодні демо о 16:00")
    llm = FakeSummarizer()
    r = await run(db, llm)
    assert r.count("skipped_today") == 1
    assert llm.calls == [] and db.get_summary(CHAT, TODAY) is None


async def test_draft_finalized_next_day_without_llm(db):
    add(db, TODAY, "Сьогодні демо о 16:00")
    llm = FakeSummarizer()
    r1 = await run(db, llm, include_today=True)
    assert r1.count("draft") == 1 and len(llm.calls) == 1
    assert not db.get_summary(CHAT, TODAY).is_final

    tomorrow_9am = datetime(2026, 12, 5, 7, 0, tzinfo=UTC)  # 09:00 Kyiv
    r2 = await run(db, llm, now=tomorrow_9am)
    assert r2.count("finalized_free") == 1
    assert len(llm.calls) == 1  # still one call in total
    assert db.get_summary(CHAT, TODAY).is_final


async def test_draft_with_later_messages_is_resummarized(db):
    add(db, TODAY, "Сьогодні демо о 16:00", hour=10)
    llm = FakeSummarizer()
    await run(db, llm, include_today=True)
    add(db, TODAY, "Демо перенесли на завтра", hour=18)
    tomorrow_9am = datetime(2026, 12, 5, 7, 0, tzinfo=UTC)
    r = await run(db, llm, now=tomorrow_9am)
    assert r.count("summarized") == 1 and len(llm.calls) == 2
    assert llm.calls[-1][2] == 2  # saw both messages
    assert db.get_summary(CHAT, TODAY).is_final


async def test_late_message_reopens_finished_day(db):
    add(db, YESTERDAY, "Запуск CRM 15.12")
    llm = FakeSummarizer()
    await run(db, llm)
    add(db, YESTERDAY, "Уточнення: запуск 16.12", hour=23)  # arrives after the summary
    r = await run(db, llm)
    assert r.count("summarized") == 1 and len(llm.calls) == 2


async def test_noise_only_day_costs_nothing(db):
    add(db, YESTERDAY, "+", "ок", "👍", "дякую")
    llm = FakeSummarizer()
    r = await run(db, llm)
    assert r.count("empty_free") == 1 and llm.calls == []
    s = db.get_summary(CHAT, YESTERDAY)
    assert s.is_empty and s.model == NO_LLM_MODEL
    assert (await run(db, llm)).outcomes == []  # and is never re-asked


async def test_llm_says_no_work_content(db):
    add(db, YESTERDAY, "Хто йде на обід?", "Я за піцу")
    llm = FakeSummarizer(work=False)
    await run(db, llm)
    assert db.get_summary(CHAT, YESTERDAY).is_empty
    assert (await run(db, llm)).outcomes == [] and len(llm.calls) == 1


async def test_failed_day_is_retried_and_others_continue(db):
    add(db, "2026-12-02", "День 1: план")
    add(db, YESTERDAY, "День 2: план")
    llm = FakeSummarizer(fail_days={"2026-12-02"})
    r1 = await run(db, llm)
    assert [o.action for o in r1.outcomes] == ["error", "summarized"]
    assert db.get_summary(CHAT, "2026-12-02") is None  # nothing stored for the failure

    llm.fail_days.clear()
    r2 = await run(db, llm)
    assert [(o.day, o.action) for o in r2.outcomes] == [("2026-12-02", "summarized")]


# ------------------------------------------------------- whole pipeline


async def test_concurrent_pipelines_pay_once(tmp_path):
    """Manual sync_now while the 09:00 job runs: the second must not call the LLM."""
    path = tmp_path / "db.sqlite"
    db_a, db_b = Database(path), Database(path)
    db_a.upsert_chat(CHAT, "group", "CRM project", None)
    add(db_a, YESTERDAY, "Запуск CRM 15.12")
    gate = asyncio.Event()
    llm = FakeSummarizer(gate=gate)
    s = settings(tmp_path)
    try:
        run_a = asyncio.create_task(run_pipeline(db_a, None, llm, s, now=NOW))
        await asyncio.sleep(0.01)  # A holds the lock and waits inside the LLM call
        r_b = await run_pipeline(db_b, None, llm, s, now=NOW)
        assert r_b.status == "already_running"
        gate.set()
        r_a = await run_a
        assert r_a.status == "ok" and r_a.summaries.count("summarized") == 1
        assert len(llm.calls) == 1
        r_c = await run_pipeline(db_b, None, llm, s, now=NOW)  # afterwards: nothing to do
        assert r_c.summaries.outcomes == [] and len(llm.calls) == 1
    finally:
        db_a.close()
        db_b.close()


async def test_summary_json_is_stored_verbatim(db):
    add(db, YESTERDAY, "Бюджет погоджено: 120к")
    await run(db, FakeSummarizer())
    data = json.loads(db.get_summary(CHAT, YESTERDAY).summary_json)
    assert data["headline"].startswith(YESTERDAY)
