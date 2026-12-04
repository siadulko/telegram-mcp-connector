"""Command-line entry point: setup, diagnostics and (later) manual sync/demo."""

from __future__ import annotations

import argparse
import asyncio
import sys

from .config import ConfigError, Settings, load_settings
from .db import Database
from .ingest import sync_once
from .logging_setup import setup_logging
from .telegram import (
    NotAuthorizedError,
    TelethonSource,
    connect_authorized,
    interactive_login,
    list_chats,
)


def _check_config(s: Settings, _args: argparse.Namespace) -> int:
    print(f"TG_API_ID:          {'set' if s.tg_api_id else 'MISSING'}")
    print(f"TG_API_HASH:        {'set' if s.tg_api_hash else 'MISSING'}")
    print(f"TG_PHONE:           {'set' if s.tg_phone else 'not set'}")
    print(f"TG_SESSION_PATH:    {s.tg_session_path}")
    print(f"ANTHROPIC_API_KEY:  {'set' if s.anthropic_api_key else 'MISSING'}")
    print(f"ANTHROPIC_MODEL:    {s.anthropic_model}")
    print(f"DB_PATH:            {s.db_path}")
    print(f"SYNC_CHATS:         {s.sync_chats or 'all dialogs of SYNC_KINDS'}")
    print(f"SYNC_KINDS:         {', '.join(s.sync_kinds)}")
    print(f"SYNC_DAILY_AT:      {s.sync_daily_at:%H:%M}")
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


async def _sync_async(s: Settings, only: list[int] | None) -> int:
    client = await connect_authorized(s)
    db = Database(s.db_path)
    try:
        result = await sync_once(db, TelethonSource(client, s.summary_timezone), s, only=only)
    finally:
        db.close()
        await client.disconnect()

    if result.status == "already_running":
        print(f"Sync is already running ({result.lock_holder}); nothing done.")
        return 0
    for name in result.unmatched:
        print(f"warning: SYNC_CHATS entry {name!r} not found")
    print(f"{'CHAT ID':>16}  {'NEW':>5}  {'CURSOR':>8}  TITLE")
    for c in result.chats:
        note = " [first sync]" if c.first_sync else ""
        note += f" ERROR: {c.error}" if c.error else ""
        print(f"{c.chat_id:>16}  {c.new_messages:>5}  {c.cursor or '-':>8}  {c.title}{note}")
    print(f"\n{len(result.chats)} chats, {result.total_new} new messages, "
          f"{len(result.errors)} errors")
    if result.excluded:
        reasons = sorted({reason for _, reason in result.excluded})
        print(f"{len(result.excluded)} chats always excluded: {', '.join(reasons)}")
    return 1 if result.errors else 0


def _sync(s: Settings, args: argparse.Namespace) -> int:
    return asyncio.run(_sync_async(s, args.chat or None))


def _status(s: Settings, _args: argparse.Namespace) -> int:
    db = Database(s.db_path)
    try:
        rows = db.sync_overview()
        total = db.count_messages()
    finally:
        db.close()
    if not rows:
        print("Nothing synced yet. Run `tg-connector sync`.")
        return 0
    print(f"{'CHAT ID':>16}  {'KIND':<10}  {'STORED':>6}  {'CURSOR':>8}  {'LAST SYNC (UTC)':<19}  TITLE")
    for r in rows:
        last = (r["last_synced_at"] or "-")[:19].replace("T", " ")
        print(f"{r['chat_id']:>16}  {r['kind']:<10}  {r['n']:>6}  "
              f"{r['last_message_id'] or '-':>8}  {last:<19}  {r['title']}")
    print(f"\n{len(rows)} chats, {total} messages stored")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tg-connector")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate .env (secret values are never printed)")
    sub.add_parser("login", help="one-time interactive Telegram login")
    p_list = sub.add_parser("list-chats", help="list your Telegram dialogs")
    p_list.add_argument("--limit", type=int, default=None, help="max dialogs to show")
    p_sync = sub.add_parser("sync", help="fetch new messages into the local DB (no LLM)")
    p_sync.add_argument("--chat", type=int, action="append",
                        help="limit to this chat id (repeatable)")
    sub.add_parser("status", help="show per-chat cursors and stored message counts")
    args = parser.parse_args(argv)

    handlers = {
        "check-config": _check_config,
        "login": _login,
        "list-chats": _list_chats,
        "sync": _sync,
        "status": _status,
    }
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
