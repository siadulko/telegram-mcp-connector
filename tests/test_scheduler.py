from datetime import date, time
from zoneinfo import ZoneInfo

from tg_connector import scheduler
from tg_connector.config import PROJECT_ROOT, Secret, Settings
from tg_connector.db import Database
from tg_connector.models import StoredMessage


def settings(tmp_path, tz="Europe/Kyiv", at=time(9, 0), every=None) -> Settings:
    return Settings(
        tg_api_id=1, tg_api_hash=Secret("SECRET-HASH"), tg_phone=Secret("+380000"),
        tg_session_path=tmp_path / "s.session", anthropic_api_key=Secret("sk-ant-SECRET"),
        anthropic_model="m", db_path=tmp_path / "data" / "connector.db",
        summary_timezone=ZoneInfo(tz), sync_daily_at=at, sync_interval_hours=every,
    )


def test_plist_runs_sync_daily_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "local_run_time", lambda at, tz, on=None: (time(9, 0), False))
    p = scheduler.build_plist(settings(tmp_path), python="/venv/bin/python")
    assert p["Label"] == scheduler.LABEL
    assert p["ProgramArguments"] == ["/venv/bin/python", "-m", "tg_connector.cli", "sync"]
    assert "--include-today" not in p["ProgramArguments"]  # scheduled runs never pay for today
    assert p["StartCalendarInterval"] == {"Hour": 9, "Minute": 0}
    assert "StartInterval" not in p
    assert scheduler.describe(p) == "every day at 09:00 local time"
    assert p["WorkingDirectory"] == str(PROJECT_ROOT)
    assert p["StandardOutPath"].endswith("data/logs/daily-sync.log")
    dumped = repr(p)
    for secret in ("SECRET-HASH", "sk-ant-SECRET", "+380000"):
        assert secret not in dumped


def test_plist_every_n_hours_without_secrets(tmp_path):
    p = scheduler.build_plist(settings(tmp_path, every=6), python="/venv/bin/python")
    assert p["StartInterval"] == 6 * 3600
    assert "StartCalendarInterval" not in p  # SYNC_DAILY_AT is unused in this mode
    assert p["ProgramArguments"] == ["/venv/bin/python", "-m", "tg_connector.cli", "sync"]
    assert scheduler.describe(p) == "every 6 h"
    dumped = repr(p)
    for secret in ("SECRET-HASH", "sk-ant-SECRET", "+380000"):
        assert secret not in dumped


def test_local_run_time_same_zone(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Kyiv")
    import time as _t
    _t.tzset()
    try:
        local, differ = scheduler.local_run_time(time(9, 0), ZoneInfo("Europe/Kyiv"),
                                                 on=date(2026, 12, 5))
        assert local == time(9, 0) and differ is False
    finally:
        monkeypatch.delenv("TZ")
        _t.tzset()


def test_local_run_time_converts_other_zone(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    import time as _t
    _t.tzset()
    try:
        # 09:00 Kyiv in December (UTC+2) is 07:00 on a Mac set to UTC
        local, differ = scheduler.local_run_time(time(9, 0), ZoneInfo("Europe/Kyiv"),
                                                 on=date(2026, 12, 5))
        assert local == time(7, 0) and differ is True
    finally:
        monkeypatch.delenv("TZ")
        _t.tzset()


def test_integrity_report_clean_db(tmp_path):
    from datetime import UTC, datetime

    db = Database(tmp_path / "db.sqlite")
    try:
        now = datetime(2026, 12, 5, 9, tzinfo=UTC)
        db.save_batch(1, [StoredMessage(1, i, now, "2026-12-05", 1, "A", "t") for i in (1, 2)])
        db.save_batch(1, [StoredMessage(1, 2, now, "2026-12-05", 1, "A", "t")])  # repeat
        rep = db.integrity_report()
        assert rep["messages"] == 2
        assert rep["duplicate_messages"] == 0 and rep["duplicate_summaries"] == 0
        assert rep["cursor_behind_data"] == []
    finally:
        db.close()
