"""One sync run = ingest (free) + summaries (paid) + Markdown export, under ONE lock.

Used by the CLI, the 09:00 scheduled job and the MCP `sync_now` tool. Holding
a single lock across both stages means a manual sync and the scheduled one
can never both fetch, nor both pay for the same day's summary.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from .config import Settings
from .db import Database
from .export import ExportResult, export_summaries
from .ingest import LOCK_NAME, MessageSource, SyncResult, ingest, make_owner, run_lock
from .llm import Summarizer
from .summarize import SummarizeResult, summarize_pending

log = logging.getLogger(__name__)


@dataclass
class PipelineResult:
    status: str  # "ok" | "already_running"
    sync: SyncResult | None = None
    summaries: SummarizeResult | None = None
    lock_holder: str | None = None
    export: ExportResult | None = None
    export_error: str | None = None


async def run_pipeline(
    db: Database,
    source: MessageSource | None,
    summarizer: Summarizer | None,
    settings: Settings,
    *,
    include_today: bool = False,
    only: list[int] | None = None,
    now: datetime | None = None,
    owner: str | None = None,
    export: bool = True,
) -> PipelineResult:
    """source=None skips ingest; summarizer=None skips summaries.

    At the end the Markdown export is refreshed (idempotent). An export failure
    is reported but never undoes or fails the sync itself.
    """
    owner = owner or make_owner()
    with run_lock(db, owner) as acquired:
        if not acquired:
            return PipelineResult("already_running", lock_holder=db.lock_holder(LOCK_NAME))
        result = PipelineResult("ok")
        if source is not None:
            result.sync = await ingest(db, source, settings, owner=owner, only=only, now=now)
        if summarizer is not None:
            result.summaries = await summarize_pending(
                db, summarizer, settings.summary_timezone, owner=owner,
                include_today=include_today, only=only, now=now,
            )
        if export:
            try:
                result.export = export_summaries(db, settings.summaries_dir)
            except OSError as e:
                log.error("markdown export failed: %s", e)
                result.export_error = str(e)
        return result
