import os

import pytest

from tg_connector.config import ConfigError, Secret, load_settings

ENV_KEYS = [
    "TG_API_ID", "TG_API_HASH", "TG_PHONE", "TG_SESSION_PATH", "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL", "DB_PATH", "SYNC_CHATS", "SYNC_KINDS", "SYNC_DAILY_AT",
    "INITIAL_BACKFILL_DAYS", "SUMMARY_TIMEZONE", "LOG_LEVEL", "ANTHROPIC_EFFORT",
    "SYNC_INTERVAL_HOURS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    # load_dotenv writes into os.environ; give each test a throwaway copy so
    # values loaded from a test .env never leak into other tests.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for key in ENV_KEYS:
        os.environ.pop(key, None)


def test_secret_is_hidden():
    s = Secret("super-secret")
    assert "super-secret" not in repr(s)
    assert "super-secret" not in str(s)
    assert s.get() == "super-secret"


def test_defaults_without_env():
    s = load_settings(env_file=None)
    assert s.tg_api_id is None
    assert s.sync_kinds == ("dm", "group", "supergroup")
    assert s.initial_backfill_days == 3
    assert s.anthropic_model == "claude-haiku-5-5"
    assert s.anthropic_effort == "medium"
    assert s.sync_daily_at.hour == 9 and s.sync_daily_at.minute == 0
    assert s.sync_interval_hours is None  # once a day by default
    assert s.summary_timezone.key == "UTC"
    with pytest.raises(ConfigError):
        s.require_telegram()
    with pytest.raises(ConfigError):
        s.require_anthropic()


def test_settings_repr_does_not_leak(monkeypatch):
    monkeypatch.setenv("TG_API_ID", "123")
    monkeypatch.setenv("TG_API_HASH", "hash-value-xyz")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-leak-me")
    s = load_settings(env_file=None)
    s.require_telegram()
    s.require_anthropic()
    text = repr(s)
    assert "hash-value-xyz" not in text
    assert "sk-ant-leak-me" not in text


def test_parses_lists_and_timezone(monkeypatch):
    monkeypatch.setenv("SYNC_CHATS", " @team, -100123 ,,")
    monkeypatch.setenv("SUMMARY_TIMEZONE", "Europe/Kyiv")
    s = load_settings(env_file=None)
    assert s.sync_chats == ["@team", "-100123"]
    assert s.summary_timezone.key == "Europe/Kyiv"


@pytest.mark.parametrize(
    "key,value",
    [
        ("TG_API_ID", "abc"),
        ("INITIAL_BACKFILL_DAYS", "-1"),
        ("SUMMARY_TIMEZONE", "Mars/Base"),
        ("SYNC_KINDS", "dm,forum"),
        ("SYNC_DAILY_AT", "9am"),
        ("SYNC_DAILY_AT", "25:00"),
        ("ANTHROPIC_EFFORT", "turbo"),
        ("SYNC_INTERVAL_HOURS", "0"),
        ("SYNC_INTERVAL_HOURS", "25"),
        ("SYNC_INTERVAL_HOURS", "2.5"),
    ],
)
def test_invalid_values(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError):
        load_settings(env_file=None)


def test_relative_paths_resolve_against_env_file(tmp_path, monkeypatch):
    env = tmp_path / "proj" / ".env"
    env.parent.mkdir()
    env.write_text("DB_PATH=data/x.db\nTG_SESSION_PATH=/abs/s.session\n")
    monkeypatch.chdir(tmp_path)  # started from another directory
    s = load_settings(env)
    assert s.db_path == env.parent / "data" / "x.db"
    assert str(s.tg_session_path) == "/abs/s.session"


def test_sync_interval_hours(monkeypatch):
    monkeypatch.setenv("SYNC_INTERVAL_HOURS", " 6 ")
    assert load_settings(env_file=None).sync_interval_hours == 6
