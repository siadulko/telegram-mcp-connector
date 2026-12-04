"""Summarize stage: turn stored messages into one summary per (chat, day).

Spending rules (every LLM call costs money, so each one must be necessary):
  1. Only days that need it: no summary yet, or new messages arrived after the
     last summary (db.days_needing_summary).
  2. Today is skipped unless include_today=True: the day isn't over, a summary
     now would be redone tomorrow anyway.
  3. A draft for a day that has ended, with no messages after it, is marked
     final WITHOUT an LLM call.
  4. A day that is empty after the noise filter is stored as "empty" WITHOUT
     an LLM call.
  5. A failed or refused call stores nothing for that day, so the next run
     retries it; other days continue.
  6. The caller holds the run lock, so two runs can't pay for the same day.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .db import Database
from .ingest import renew_lock
from .llm import Summarizer, Usage
from .models import DailySummary
from .noise import filter_noise

log = logging.getLogger(__name__)

EMPTY_SUMMARY = json.dumps(
    {"has_work_content": False, "headline": "", "topics": [], "decisions": [],
     "action_items": [], "open_questions": [], "participants": []},
    ensure_ascii=False,
)
NO_LLM_MODEL = "none (noise filter)"


@dataclass
class DayOutcome:
    chat_id: int
    day: str
    action: str  # summarized | draft | finalized_free | empty_free | skipped_today | error
    detail: str = ""


@dataclass
class SummarizeResult:
    outcomes: list[DayOutcome] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    def count(self, action: str) -> int:
        return sum(1 for o in self.outcomes if o.action == action)

    @property
    def errors(self) -> list[DayOutcome]:
        return [o for o in self.outcomes if o.action == "error"]


async def summarize_pending(
    db: Database,
    summarizer: Summarizer,
    tz,
    *,
    owner: str,
    include_today: bool = False,
    only: list[int] | None = None,
    now: datetime | None = None,
) -> SummarizeResult:
    """Caller must hold the run lock as `owner`."""
    now = now or datetime.now(UTC)
    today = now.astimezone(tz).date().isoformat()
    result = SummarizeResult()
    wanted = set(only) if only else None

    for d in db.days_needing_summary(today):
        if wanted is not None and d.chat_id not in wanted:
            continue
        is_today = d.day >= today
        if is_today and not include_today:
            result.outcomes.append(DayOutcome(d.chat_id, d.day, "skipped_today"))
            continue

        existing = db.get_summary(d.chat_id, d.day)
        if (
            existing is not None
            and not is_today
            and existing.covered_max_message_id >= d.max_message_id
            and db.mark_final(d.chat_id, d.day, d.max_message_id)
        ):
            result.outcomes.append(DayOutcome(d.chat_id, d.day, "finalized_free"))
            continue

        rows = db.messages_for_day(d.chat_id, d.day)
        times = {
            r["message_id"]: datetime.fromisoformat(r["date_utc"]).astimezone(tz).strftime("%H:%M")
            for r in rows
        }
        kept, dropped = filter_noise(rows, times)

        if not kept:
            db.upsert_summary(DailySummary(
                chat_id=d.chat_id, day=d.day, summary_json=EMPTY_SUMMARY, is_empty=True,
                is_final=not is_today, covered_max_message_id=d.max_message_id,
                message_count=len(rows), model=NO_LLM_MODEL,
            ))
            result.outcomes.append(
                DayOutcome(d.chat_id, d.day, "empty_free", f"{dropped} noise messages")
            )
            continue

        chat = db.get_chat(d.chat_id)
        title = chat["title"] if chat else str(d.chat_id)
        try:
            out = await summarizer.summarize(title, d.day, kept)
        except Exception as e:  # noqa: BLE001 - one bad day must not stop the rest
            log.error("summary %s %s failed: %s: %s", d.chat_id, d.day, type(e).__name__, e)
            result.outcomes.append(
                DayOutcome(d.chat_id, d.day, "error", f"{type(e).__name__}: {e}")
            )
            continue
        result.usage.add(out.usage)

        db.upsert_summary(DailySummary(
            chat_id=d.chat_id, day=d.day,
            summary_json=json.dumps(out.data, ensure_ascii=False),
            is_empty=not out.has_work_content, is_final=not is_today,
            covered_max_message_id=d.max_message_id, message_count=len(rows),
            model=out.model,
        ))
        result.outcomes.append(DayOutcome(
            d.chat_id, d.day, "draft" if is_today else "summarized",
            f"{len(kept)} kept / {dropped} noise",
        ))
        renew_lock(db, owner)

    log.info(
        "summaries: %d new, %d drafts, %d finalized free, %d empty free, %d errors, "
        "%d LLM calls", result.count("summarized"), result.count("draft"),
        result.count("finalized_free"), result.count("empty_free"), len(result.errors),
        result.usage.calls,
    )
    return result
