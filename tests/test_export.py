"""Markdown export: readable files, idempotent, no duplicates, run after every sync."""

import json
from zoneinfo import ZoneInfo

from tg_connector.config import Secret, Settings
from tg_connector.db import Database
from tg_connector.export import export_summaries, render_markdown, slugify
from tg_connector.models import DailySummary
from tg_connector.pipeline import run_pipeline

KYIV = ZoneInfo("Europe/Kyiv")


def settings(tmp_path) -> Settings:
    return Settings(
        tg_api_id=1, tg_api_hash=Secret("h"), tg_phone=Secret(""),
        tg_session_path=tmp_path / "s.session", anthropic_api_key=Secret("k"),
        anthropic_model="m", db_path=tmp_path / "data" / "connector.db",
        summary_timezone=KYIV,
    )


def summary(chat_id, day, headline="Launch moved", empty=False, final=True, cover=10):
    data = {"has_work_content": not empty, "headline": headline,
            "topics": [{"title": "Launch", "summary": "Moved to 15.01."}],
            "decisions": ["Pilot for sales only"],
            "action_items": [{"owner": "Ann", "task": "Migrate data", "due": "15.01"}],
            "open_questions": ["Who cleans duplicates?"], "participants": ["Ann", "Bob"]}
    return DailySummary(chat_id=chat_id, day=day, summary_json=json.dumps(data),
                        is_empty=empty, is_final=final, covered_max_message_id=cover,
                        message_count=7, model="test-model")


def seed(db):
    db.upsert_chat(-1, "group", "Проєкт: нова CRM", None)
    db.upsert_chat(2, "dm", "Ann", "ann")
    db.upsert_summary(summary(-1, "2026-12-04"))
    db.upsert_summary(summary(-1, "2026-12-05", final=False))
    db.upsert_summary(summary(2, "2026-12-05", empty=True))


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_slugify_keeps_cyrillic_and_is_file_safe():
    assert slugify("Проєкт: нова CRM", 1) == "проєкт-нова-crm"
    assert slugify("Офіс — загальне» (шум)", 1) == "офіс-загальне-шум"
    assert slugify("a/b\\c..d", 1) == "a-b-c-d"
    assert slugify("🙂🙂", -42) == "chat--42"
    assert len(slugify("x" * 500, 1)) <= 60


def test_layout_and_index(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    try:
        seed(db)
        res = export_summaries(db, tmp_path / "out")
    finally:
        db.close()
    files = snapshot(tmp_path / "out")
    assert set(files) == {"index.md", "2026-12-04/проєкт-нова-crm.md",
                          "2026-12-05/проєкт-нова-crm.md", "2026-12-05/ann.md"}
    assert res.files == 3 and res.days == ["2026-12-04", "2026-12-05"]
    index = files["index.md"]
    assert index.index("## 2026-12-05") < index.index("## 2026-12-04")  # newest first
    assert "[Ann](2026-12-05/ann.md): nothing work-related" in index
    assert "(2026-12-05/проєкт-нова-crm.md) (draft): Launch moved" in index
    doc = files["2026-12-04/проєкт-нова-crm.md"]
    assert doc.startswith("# Проєкт: нова CRM — 2026-12-04")
    assert "## Decisions" in doc and "- [ ] **Ann**: Migrate data _(due 15.01)_" in doc


def test_second_export_changes_nothing(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    try:
        seed(db)
        export_summaries(db, tmp_path / "out")
        before = snapshot(tmp_path / "out")
        again = export_summaries(db, tmp_path / "out")
    finally:
        db.close()
    assert again.written == 0 and again.removed == 0
    assert snapshot(tmp_path / "out") == before


def test_updated_summary_rewrites_file_and_rename_leaves_no_duplicate(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    out = tmp_path / "out"
    try:
        seed(db)
        export_summaries(db, out)
        db.upsert_summary(summary(-1, "2026-12-05", headline="Price agreed", final=True,
                                  cover=20))
        db.upsert_chat(-1, "group", "CRM rollout", None)  # renamed chat -> new slug
        res = export_summaries(db, out)
    finally:
        db.close()
    files = snapshot(out)
    assert "2026-12-05/crm-rollout.md" in files
    assert not any("проєкт" in f for f in files)  # old-title files removed, no duplicates
    assert res.removed == 2
    assert "Price agreed" in files["2026-12-05/crm-rollout.md"]
    assert "draft" not in files["2026-12-05/crm-rollout.md"]


def test_same_title_two_chats_do_not_overwrite_each_other(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    try:
        db.upsert_chat(1, "dm", "Ann", None)
        db.upsert_chat(2, "dm", "Ann", None)
        db.upsert_summary(summary(1, "2026-12-05", headline="one"))
        db.upsert_summary(summary(2, "2026-12-05", headline="two"))
        res = export_summaries(db, tmp_path / "out")
    finally:
        db.close()
    assert res.files == 2
    assert {"2026-12-05/ann.md", "2026-12-05/ann-2.md"} <= set(snapshot(tmp_path / "out"))


def test_empty_day_rendered_without_llm_fields():
    text = render_markdown("Ann", summary(2, "2026-12-05", empty=True))
    assert "Nothing work-related" in text and "## Topics" not in text


async def test_pipeline_exports_after_sync_and_is_idempotent(tmp_path):
    s = settings(tmp_path)
    db = Database(s.db_path)
    try:
        seed(db)
        first = await run_pipeline(db, None, None, s)
        second = await run_pipeline(db, None, None, s)
    finally:
        db.close()
    assert s.summaries_dir == tmp_path / "data" / "summaries"
    assert first.export.files == 3 and first.export.written == 4  # 3 summaries + index
    assert second.export.written == 0
    assert (s.summaries_dir / "index.md").exists()
    assert oct(s.summaries_dir.stat().st_mode & 0o777) == "0o700"


async def test_export_failure_does_not_fail_the_sync(tmp_path):
    s = settings(tmp_path)
    db = Database(s.db_path)
    try:
        seed(db)
        s.summaries_dir.write_text("not a folder")  # export target is blocked
        res = await run_pipeline(db, None, None, s)
    finally:
        db.close()
    assert res.status == "ok" and res.export is None and res.export_error
