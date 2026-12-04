"""Plain data objects shared between Telegram, storage and summarization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class StoredMessage:
    chat_id: int
    message_id: int
    date_utc: datetime
    local_day: str  # YYYY-MM-DD in SUMMARY_TIMEZONE, fixed at ingest time
    sender_id: int | None
    sender_name: str | None
    text: str  # may be "" for media-only messages
    is_outgoing: bool = False
    reply_to_id: int | None = None
    media_type: str | None = None  # "photo", "document", "sticker", ... or None
    is_service: bool = False  # joins, pins, title changes, etc.


@dataclass(frozen=True)
class DayToSummarize:
    chat_id: int
    day: str
    max_message_id: int
    message_count: int


@dataclass(frozen=True)
class DailySummary:
    chat_id: int
    day: str
    summary_json: str  # structured output from the LLM
    is_empty: bool  # True = nothing work-relevant that day (still recorded, never re-asked)
    is_final: bool  # False while the day is still in progress
    covered_max_message_id: int  # highest message id the summary saw
    message_count: int
    model: str
    updated_at: datetime | None = None
