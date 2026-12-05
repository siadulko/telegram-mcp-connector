"""Settings loaded from environment / .env.

Secrets are wrapped in `Secret` so they never leak through repr(), logs or
tracebacks by accident. Required values are validated lazily per feature
(`require_telegram`, `require_anthropic`), so e.g. `get_summaries` works even
when Telegram credentials are absent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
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


SUPPORTED_KINDS = ("dm", "bot", "group", "supergroup", "channel")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Short structured summaries of a few dozen messages: Haiku is enough and
# ~40x cheaper per token than Opus. Override with ANTHROPIC_MODEL.
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_KINDS = ("dm", "group", "supergroup")


def _daily_time(name: str, default: str) -> time:
    raw = os.getenv(name, "").strip() or default
    try:
        hh, mm = raw.split(":")
        return time(int(hh), int(mm))
    except ValueError as e:
        raise ConfigError(f"{name} must be HH:MM, got {raw!r}") from e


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
    sync_kinds: tuple[str, ...] = DEFAULT_KINDS
    sync_daily_at: time = field(default_factory=lambda: time(9, 0))
    # None = once a day at sync_daily_at; N = every N hours (then sync_daily_at is unused)
    sync_interval_hours: int | None = None
    initial_backfill_days: int = 3
    summary_timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))

    log_level: str = "INFO"
    anthropic_effort: str = "medium"

    @property
    def summaries_dir(self) -> Path:
        """Markdown export of daily summaries, next to the database."""
        return self.db_path.parent / "summaries"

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


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def find_env_file() -> Path | None:
    """.env in the current directory, else in the project root.

    MCP clients (Claude Desktop) may start the server from any directory.
    """
    for candidate in (Path.cwd() / ".env", PROJECT_ROOT / ".env"):
        if candidate.exists():
            return candidate
    return None


def load_settings(env_file: str | os.PathLike[str] | None = ".env") -> Settings:
    base = Path.cwd()
    if env_file and Path(env_file).exists():
        # Real environment variables take precedence over .env.
        load_dotenv(env_file, override=False)
        # Relative paths in .env are relative to the .env file, not to cwd.
        base = Path(env_file).resolve().parent

    def _path(name: str, default: str) -> Path:
        p = Path(os.getenv(name, "").strip() or default).expanduser()
        return p if p.is_absolute() else base / p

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

    backfill = _int("INITIAL_BACKFILL_DAYS", 3)
    if backfill < 0:
        raise ConfigError("INITIAL_BACKFILL_DAYS must be >= 0")

    interval_raw = os.getenv("SYNC_INTERVAL_HOURS", "").strip()
    interval = _int("SYNC_INTERVAL_HOURS", 0) if interval_raw else None
    if interval is not None and not 1 <= interval <= 24:
        raise ConfigError("SYNC_INTERVAL_HOURS must be empty (daily) or 1..24")

    effort = (os.getenv("ANTHROPIC_EFFORT", "").strip() or "medium").lower()
    if effort not in EFFORT_LEVELS:
        raise ConfigError(f"ANTHROPIC_EFFORT must be one of {EFFORT_LEVELS}, got {effort!r}")

    kinds = tuple(k.lower() for k in _list("SYNC_KINDS")) or DEFAULT_KINDS
    unknown = set(kinds) - set(SUPPORTED_KINDS)
    if unknown:
        raise ConfigError(
            f"SYNC_KINDS has unknown values {sorted(unknown)}; allowed: {SUPPORTED_KINDS}"
        )

    return Settings(
        tg_api_id=api_id,
        tg_api_hash=Secret(os.getenv("TG_API_HASH", "").strip()),
        tg_phone=Secret(os.getenv("TG_PHONE", "").strip()),
        tg_session_path=_path("TG_SESSION_PATH", "data/telegram.session"),
        anthropic_api_key=Secret(os.getenv("ANTHROPIC_API_KEY", "").strip()),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL,
        anthropic_effort=effort,
        db_path=_path("DB_PATH", "data/connector.db"),
        sync_chats=_list("SYNC_CHATS"),
        sync_kinds=kinds,
        sync_daily_at=_daily_time("SYNC_DAILY_AT", "09:00"),
        sync_interval_hours=interval,
        initial_backfill_days=backfill,
        summary_timezone=tz,
        log_level=(os.getenv("LOG_LEVEL", "").strip() or "INFO").upper(),
    )
