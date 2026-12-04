"""Command-line entry point: setup, diagnostics and (later) manual sync/demo."""

from __future__ import annotations

import argparse
import asyncio
import sys

from .config import ConfigError, Settings, load_settings
from .logging_setup import setup_logging
from .telegram import NotAuthorizedError, connect_authorized, interactive_login, list_chats


def _check_config(s: Settings, _args: argparse.Namespace) -> int:
    print(f"TG_API_ID:          {'set' if s.tg_api_id else 'MISSING'}")
    print(f"TG_API_HASH:        {'set' if s.tg_api_hash else 'MISSING'}")
    print(f"TG_PHONE:           {'set' if s.tg_phone else 'not set'}")
    print(f"TG_SESSION_PATH:    {s.tg_session_path}")
    print(f"ANTHROPIC_API_KEY:  {'set' if s.anthropic_api_key else 'MISSING'}")
    print(f"ANTHROPIC_MODEL:    {s.anthropic_model}")
    print(f"DB_PATH:            {s.db_path}")
    print(f"SYNC_CHATS:         {s.sync_chats or 'all dialogs'}")
    print(f"SYNC_INTERVAL:      {s.sync_interval_seconds}s")
    print(f"INITIAL_BACKFILL:   {s.initial_backfill_days} days")
    print(f"SUMMARY_TIMEZONE:   {s.summary_timezone.key}")
    return 0


def _login(s: Settings, _args: argparse.Namespace) -> int:
    who = asyncio.run(interactive_login(s))
    print(f"Logged in as {who}. Session saved to {s.tg_session_path} (mode 600).")
    return 0


async def _list_chats_async(s: Settings, limit: int | None) -> int:
    client = await connect_authorized(s)
    try:
        chats = await list_chats(client, limit=limit)
    finally:
        await client.disconnect()
    print(f"{'ID':>16}  {'KIND':<10}  {'UNREAD':>6}  TITLE")
    for c in chats:
        handle = f"  (@{c.username})" if c.username else ""
        print(f"{c.id:>16}  {c.kind:<10}  {c.unread:>6}  {c.title}{handle}")
    print(f"\n{len(chats)} chats")
    return 0


def _list_chats(s: Settings, args: argparse.Namespace) -> int:
    return asyncio.run(_list_chats_async(s, args.limit))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tg-connector")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate .env (secret values are never printed)")
    sub.add_parser("login", help="one-time interactive Telegram login")
    p_list = sub.add_parser("list-chats", help="list your Telegram dialogs")
    p_list.add_argument("--limit", type=int, default=None, help="max dialogs to show")
    args = parser.parse_args(argv)

    handlers = {"check-config": _check_config, "login": _login, "list-chats": _list_chats}
    try:
        settings = load_settings()
        setup_logging(settings.log_level)
        return handlers[args.command](settings, args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    except NotAuthorizedError as e:
        print(str(e), file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
