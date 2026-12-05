"""Command-line entry point: setup, sync, summaries, export, diagnostics, schedule."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .config import PROJECT_ROOT, ConfigError, Settings, find_env_file, load_settings
from .db import Database
from .llm import ClaudeSummarizer, render_summary
from .logging_setup import setup_logging
from .pipeline import PipelineResult, run_pipeline
from .summarize import SummarizeResult
from .telegram import (
    NotAuthorizedError,
    TelethonSource,
    connect_authorized,
    interactive_login,
    list_chats,
)


def _show_path(p: Path) -> str:
    """Path relative to the project (keeps home-directory paths out of logs)."""
    try:
        return str(p.resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return str(p)


def _check_config(s: Settings, _args: argparse.Namespace) -> int:
    print(f"TG_API_ID:          {'set' if s.tg_api_id else 'MISSING'}")
    print(f"TG_API_HASH:        {'set' if s.tg_api_hash else 'MISSING'}")
    print(f"TG_PHONE:           {'set' if s.tg_phone else 'not set'}")
    print(f"TG_SESSION_PATH:    {_show_path(s.tg_session_path)}")
    print(f"ANTHROPIC_API_KEY:  {'set' if s.anthropic_api_key else 'MISSING'}")
    print(f"ANTHROPIC_MODEL:    {s.anthropic_model} (effort {s.anthropic_effort})")
    print(f"DB_PATH:            {_show_path(s.db_path)}")
    print(f"SYNC_CHATS:         {s.sync_chats or 'all dialogs of SYNC_KINDS'}")
    print(f"SYNC_KINDS:         {', '.join(s.sync_kinds)}")
    if s.sync_interval_hours:
        print(f"SYNC_INTERVAL:      every {s.sync_interval_hours} h (SYNC_DAILY_AT unused)")
    else:
        print(f"SYNC_DAILY_AT:      {s.sync_daily_at:%H:%M} (once a day)")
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


def _make_summarizer(s: Settings) -> ClaudeSummarizer | None:
    if not s.anthropic_api_key:
        return None
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=s.anthropic_api_key.get())
    return ClaudeSummarizer(client, s.anthropic_model, s.anthropic_effort)


def _print_sync(result: PipelineResult) -> int:
    r = result.sync
    if r is None:
        return 0
    for name in r.unmatched:
        print(f"warning: SYNC_CHATS entry {name!r} not found")
    print(f"{'CHAT ID':>16}  {'NEW':>5}  {'CURSOR':>8}  TITLE")
    for c in r.chats:
        note = " [first sync]" if c.first_sync else ""
        note += f" ERROR: {c.error}" if c.error else ""
        print(f"{c.chat_id:>16}  {c.new_messages:>5}  {c.cursor or '-':>8}  {c.title}{note}")
    print(f"\n{len(r.chats)} chats, {r.total_new} new messages, {len(r.errors)} errors")
    if r.excluded:
        reasons = sorted({reason for _, reason in r.excluded})
        print(f"{len(r.excluded)} chats always excluded: {', '.join(reasons)}")
    return 1 if r.errors else 0


def _print_export(result: PipelineResult) -> int:
    if result.export_error:
        print(f"\nMarkdown export FAILED: {result.export_error}")
        return 1
    e = result.export
    if e is not None:
        print(f"\nMarkdown: {e.files} summary files in {_show_path(e.root)}/ "
              f"({e.written} updated, {e.removed} removed); open {_show_path(e.root)}/index.md")
    return 0


def _print_summaries(r: SummarizeResult | None) -> int:
    if r is None:
        return 0
    print("\nSummaries:")
    for o in r.outcomes:
        if o.action == "skipped_today":
            continue
        detail = f" ({o.detail})" if o.detail else ""
        print(f"  {o.day}  chat {o.chat_id}: {o.action}{detail}")
    skipped = r.count("skipped_today")
    if skipped:
        print(f"  {skipped} chat(s) with messages today: not summarized yet "
              "(day not over; use --include-today)")
    u = r.usage
    print(f"  LLM calls: {u.calls}  tokens in/out: {u.input_tokens}/{u.output_tokens}  "
          f"cache read: {u.cache_read_tokens}")
    return 1 if r.errors else 0


async def _sync_async(s: Settings, args: argparse.Namespace) -> int:
    summarizer = None if args.no_summarize else _make_summarizer(s)
    if not args.no_summarize and summarizer is None:
        print("note: ANTHROPIC_API_KEY not set, fetching messages only", file=sys.stderr)
    client = await connect_authorized(s)
    db = Database(s.db_path)
    try:
        result = await run_pipeline(
            db, TelethonSource(client, s.summary_timezone), summarizer, s,
            include_today=args.include_today, only=args.chat or None,
        )
    finally:
        db.close()
        await client.disconnect()
    if result.status == "already_running":
        print(f"Sync is already running ({result.lock_holder}); nothing done.")
        return 0
    return max(_print_sync(result), _print_summaries(result.summaries),
               _print_export(result))


def _sync(s: Settings, args: argparse.Namespace) -> int:
    return asyncio.run(_sync_async(s, args))


async def _summarize_async(s: Settings, args: argparse.Namespace) -> int:
    s.require_anthropic()
    db = Database(s.db_path)
    try:
        result = await run_pipeline(
            db, None, _make_summarizer(s), s,
            include_today=args.include_today, only=args.chat or None,
        )
    finally:
        db.close()
    if result.status == "already_running":
        print(f"Sync is already running ({result.lock_holder}); nothing done.")
        return 0
    return max(_print_summaries(result.summaries), _print_export(result))


def _summarize(s: Settings, args: argparse.Namespace) -> int:
    return asyncio.run(_summarize_async(s, args))


def _summaries(s: Settings, args: argparse.Namespace) -> int:
    db = Database(s.db_path)
    try:
        rows = db.get_summaries(chat_id=args.chat, day_from=args.date_from,
                                day_to=args.date_to, include_empty=args.all)
        titles = {r["chat_id"]: r["title"] for r in db.sync_overview()}
    finally:
        db.close()
    if not rows:
        print("No summaries yet. Run `tg-connector sync` (or `summarize`).")
        return 0
    for r in rows:
        state = "final" if r.is_final else "draft"
        print(f"=== {r.day} | {titles.get(r.chat_id, r.chat_id)} | {state}, "
              f"{r.message_count} msgs, {r.model} ===")
        print("(nothing work-related)" if r.is_empty else render_summary(r.summary_json))
        print()
    return 0


def _export(s: Settings, _args: argparse.Namespace) -> int:
    """Rebuild the Markdown files from the database (no Telegram, no LLM)."""
    db = Database(s.db_path)
    try:
        result = asyncio.run(run_pipeline(db, None, None, s))
    finally:
        db.close()
    if result.status == "already_running":
        print(f"A sync is running ({result.lock_holder}); it refreshes the export when done.")
        return 0
    return _print_export(result)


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


async def _verify_async(s: Settings) -> int:
    db = Database(s.db_path)
    try:
        rep = db.integrity_report()
        cursors = {r["chat_id"]: (r["title"], r["last_message_id"]) for r in db.sync_overview()}
    finally:
        db.close()
    ok = (rep["duplicate_messages"] == 0 and rep["duplicate_summaries"] == 0
          and not rep["cursor_behind_data"])
    print(f"stored messages:        {rep['messages']}")
    print(f"stored summaries:       {rep['summaries']}")
    print(f"duplicate messages:     {rep['duplicate_messages']}")
    print(f"duplicate summaries:    {rep['duplicate_summaries']}")
    print(f"cursor behind data:     {rep['cursor_behind_data'] or 'none'}")

    # Gaps: compare each cursor with the newest message id on Telegram (read-only).
    client = await connect_authorized(s)
    try:
        print("\nnewest message on Telegram vs our cursor:")
        for chat_id, (title, cursor) in cursors.items():
            msgs = await client.get_messages(chat_id, limit=1)
            newest = msgs[0].id if msgs else 0
            state = "up to date" if cursor == newest else (
                "new messages since last sync" if newest > (cursor or 0) else "MISMATCH")
            ok = ok and state != "MISMATCH"
            print(f"  {chat_id:>16}  telegram={newest:<8} cursor={cursor or '-':<8} "
                  f"{state}  {title}")
    finally:
        await client.disconnect()
    print("\nRESULT:", "OK - no duplicates, nothing skipped" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


def _verify(s: Settings, _args: argparse.Namespace) -> int:
    return asyncio.run(_verify_async(s))


def _schedule(s: Settings, args: argparse.Namespace) -> int:
    from . import scheduler

    if args.action == "install":
        when = scheduler.install(s)
        if s.sync_interval_hours:
            print(f"Scheduled sync installed: {when}. Finished days are summarized; "
                  "today is not (no extra LLM cost).")
            differ = False
        else:
            _, differ = scheduler.local_run_time(s.sync_daily_at, s.summary_timezone)
            print(f"Daily sync installed: {when} "
                  f"({s.sync_daily_at:%H:%M} {s.summary_timezone.key}).")
        if differ:
            print("note: your Mac's timezone differs from SUMMARY_TIMEZONE; re-run "
                  "`schedule install` after DST changes to keep the exact time.")
        print(f"Log: {scheduler.log_path(s)}")
    elif args.action == "uninstall":
        removed = scheduler.uninstall()
        print("Scheduled sync removed." if removed else "Scheduled sync was not installed.")
    elif args.action == "run-now":
        scheduler.run_now()
        print(f"Started. Follow the log: tail -f '{scheduler.log_path(s)}'")
    else:
        for k, v in scheduler.status().items():
            print(f"{k:>16}: {v}")
    return 0


def _serve(s: Settings, _args: argparse.Namespace) -> int:
    from .server import serve

    asyncio.run(serve(s))  # stdio: stdout is the MCP protocol, logs go to stderr
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tg-connector")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate .env (secret values are never printed)")
    sub.add_parser("login", help="one-time interactive Telegram login")
    p_list = sub.add_parser("list-chats", help="list your Telegram dialogs")
    p_list.add_argument("--limit", type=int, default=None, help="max dialogs to show")
    p_sync = sub.add_parser("sync", help="fetch new messages, then summarize finished days")
    p_sync.add_argument("--chat", type=int, action="append",
                        help="limit to this chat id (repeatable)")
    p_sync.add_argument("--include-today", action="store_true",
                        help="also make a draft summary of today (extra LLM calls)")
    p_sync.add_argument("--no-summarize", action="store_true",
                        help="fetch messages only, no LLM calls")
    p_sum = sub.add_parser("summarize", help="summarize already-stored messages (no Telegram)")
    p_sum.add_argument("--chat", type=int, action="append")
    p_sum.add_argument("--include-today", action="store_true")
    p_show = sub.add_parser("summaries", help="print stored daily summaries")
    p_show.add_argument("--chat", type=int)
    p_show.add_argument("--from", dest="date_from", help="YYYY-MM-DD")
    p_show.add_argument("--to", dest="date_to", help="YYYY-MM-DD")
    p_show.add_argument("--all", action="store_true", help="include days with no work content")
    sub.add_parser("export", help="write summaries as Markdown to data/summaries (also "
                   "done after every sync)")
    sub.add_parser("status", help="show per-chat cursors and stored message counts")
    sub.add_parser("serve", help="run the MCP server on stdio (for Claude Desktop/Code)")
    sub.add_parser("verify", help="check: no duplicates, cursors match Telegram (read-only)")
    p_sched = sub.add_parser("schedule", help="manage the scheduled sync (macOS launchd)")
    p_sched.add_argument("action", choices=["install", "uninstall", "status", "run-now"])
    args = parser.parse_args(argv)

    handlers = {
        "check-config": _check_config,
        "login": _login,
        "list-chats": _list_chats,
        "sync": _sync,
        "summarize": _summarize,
        "summaries": _summaries,
        "export": _export,
        "status": _status,
        "serve": _serve,
        "verify": _verify,
        "schedule": _schedule,
    }
    try:
        settings = load_settings(find_env_file())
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
