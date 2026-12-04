"""Settings loaded from environment / .env.

Secrets are wrapped in `Secret` so they never leak through repr(), logs or
tracebacks by accident. Required values are validated lazily per feature
(`require_telegram`, `require_anthropic`), so e.g. `get_summaries` works even
when Telegram credentials are absent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    pass


class Secret:
    """String holder that hides its value in repr/str."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "Secret('***')" if self._value else "Secret('')"

    __str__ = __repr__


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from e


def _list(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    tg_api_id: int | None
    tg_api_hash: Secret
    tg_phone: Secret
    tg_session_path: Path

    anthropic_api_key: Secret
    anthropic_model: str

    db_path: Path

    sync_chats: list[str] = field(default_factory=list)
    sync_interval_seconds: int = 900
    initial_backfill_days: int = 7
    summary_timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))

    log_level: str = "INFO"

    def require_telegram(self) -> None:
        missing = [
            name
            for name, ok in (
                ("TG_API_ID", self.tg_api_id is not None),
                ("TG_API_HASH", bool(self.tg_api_hash)),
            )
            if not ok
        ]
        if missing:
            raise ConfigError(f"Missing Telegram settings: {', '.join(missing)}")

    def require_anthropic(self) -> None:
        if not self.anthropic_api_key:
            raise ConfigError("Missing ANTHROPIC_API_KEY")

    def ensure_dirs(self) -> None:
        """Create parent dirs for local state with owner-only permissions."""
        for path in (self.db_path, self.tg_session_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.parent.chmod(0o700)
            except OSError:
                pass


def load_settings(env_file: str | os.PathLike[str] | None = ".env") -> Settings:
    if env_file and Path(env_file).exists():
        # Real environment variables take precedence over .env.
        load_dotenv(env_file, override=False)

    api_id_raw = os.getenv("TG_API_ID", "").strip()
    try:
        api_id = int(api_id_raw) if api_id_raw else None
    except ValueError as e:
        raise ConfigError("TG_API_ID must be an integer") from e

    tz_name = os.getenv("SUMMARY_TIMEZONE", "").strip() or "UTC"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as e:
        raise ConfigError(f"Unknown SUMMARY_TIMEZONE {tz_name!r}") from e

    interval = _int("SYNC_INTERVAL_SECONDS", 900)
    backfill = _int("INITIAL_BACKFILL_DAYS", 7)
    if interval < 0 or backfill < 0:
        raise ConfigError("SYNC_INTERVAL_SECONDS and INITIAL_BACKFILL_DAYS must be >= 0")

    return Settings(
        tg_api_id=api_id,
        tg_api_hash=Secret(os.getenv("TG_API_HASH", "").strip()),
        tg_phone=Secret(os.getenv("TG_PHONE", "").strip()),
        tg_session_path=Path(os.getenv("TG_SESSION_PATH", "data/telegram.session")),
        anthropic_api_key=Secret(os.getenv("ANTHROPIC_API_KEY", "").strip()),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "").strip() or "claude-sonnet-5-5",
        db_path=Path(os.getenv("DB_PATH", "data/connector.db")),
        sync_chats=_list("SYNC_CHATS"),
        sync_interval_seconds=interval,
        initial_backfill_days=backfill,
        summary_timezone=tz,
        log_level=(os.getenv("LOG_LEVEL", "").strip() or "INFO").upper(),
    )
