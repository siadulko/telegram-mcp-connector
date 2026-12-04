"""Thin wrapper around Telethon.

Two rules:
- Only `interactive_login` may prompt for input. Everything else (sync, MCP
  server) uses `connect_authorized`, which fails fast if there is no valid
  session, because an MCP stdio server has no terminal to ask for a code.
- The session file is full account access: it is created inside a 0700 dir
  and chmod'ed to 0600 right after connecting.
"""

from __future__ import annotations

import getpass
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from telethon import TelegramClient, utils
from telethon.tl import types

from .config import ConfigError, Settings
from .models import StoredMessage

log = logging.getLogger(__name__)

ChatKind = Literal["dm", "bot", "group", "supergroup", "channel"]

# Telegram's own service account: it delivers login codes. Never stored,
# never sent to the LLM, whatever the settings say.
TELEGRAM_SERVICE_USER_ID = 777000


class NotAuthorizedError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChatInfo:
    id: int  # "marked" peer id (bot-API style): users > 0, groups/channels < 0
    kind: ChatKind
    title: str
    username: str | None
    unread: int


def classify(entity: object) -> ChatKind | None:
    """Map a Telethon entity to our chat kind; None for unsupported types."""
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "dm"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        return "supergroup" if entity.megagroup or entity.gigagroup else "channel"
    return None


def display_title(entity: object) -> str:
    if isinstance(entity, types.User):
        if entity.deleted:
            return "Deleted Account"
        name = " ".join(p for p in (entity.first_name, entity.last_name) if p)
        return name or (f"@{entity.username}" if entity.username else str(entity.id))
    return getattr(entity, "title", None) or str(getattr(entity, "id", "?"))


def _session_base(path: Path) -> str:
    # Telethon appends ".session" itself; pass the path without the suffix.
    return str(path.with_suffix("")) if path.suffix == ".session" else str(path)


def _session_file(path: Path) -> Path:
    return path if path.suffix == ".session" else path.with_name(path.name + ".session")


def _protect_session(path: Path) -> None:
    f = _session_file(path)
    if f.exists():
        f.chmod(0o600)


def make_client(settings: Settings) -> TelegramClient:
    settings.require_telegram()
    settings.ensure_dirs()
    return TelegramClient(
        _session_base(settings.tg_session_path),
        settings.tg_api_id,
        settings.tg_api_hash.get(),
        # Identify honestly as this tool rather than mimicking an official app.
        device_model="tg-mcp-connector",
        app_version="0.1.0",
    )


async def connect_authorized(settings: Settings) -> TelegramClient:
    """Connect using the saved session; never prompts."""
    client = make_client(settings)
    await client.connect()
    _protect_session(settings.tg_session_path)
    if not await client.is_user_authorized():
        await client.disconnect()
        raise NotAuthorizedError("No valid Telegram session. Run `tg-connector login` first.")
    return client


async def interactive_login(settings: Settings) -> str:
    """One-time terminal login (phone -> code -> optional 2FA password).

    Returns a short description of the logged-in account.
    """
    if not settings.tg_phone:
        raise ConfigError("TG_PHONE is required for login")
    client = make_client(settings)
    try:
        await client.start(
            phone=lambda: settings.tg_phone.get(),
            code_callback=lambda: input("Code from Telegram: ").strip(),
            password=lambda: getpass.getpass("2FA password (input hidden): "),
        )
        _protect_session(settings.tg_session_path)
        me = await client.get_me()
        return f"{display_title(me)}" + (f" (@{me.username})" if me.username else "")
    finally:
        await client.disconnect()


async def list_chats(client: TelegramClient, limit: int | None = None) -> list[ChatInfo]:
    chats: list[ChatInfo] = []
    async for dialog in client.iter_dialogs(limit=limit):
        kind = classify(dialog.entity)
        if kind is None:
            continue
        chats.append(
            ChatInfo(
                id=utils.get_peer_id(dialog.entity),
                kind=kind,
                title=display_title(dialog.entity),
                username=getattr(dialog.entity, "username", None),
                unread=dialog.unread_count,
            )
        )
    return chats


# --------------------------------------------------------------- messages

_MEDIA_NAMES = {
    types.MessageMediaPhoto: "photo",
    types.MessageMediaDocument: "document",
    types.MessageMediaWebPage: "link",
    types.MessageMediaGeo: "location",
    types.MessageMediaGeoLive: "location",
    types.MessageMediaVenue: "location",
    types.MessageMediaContact: "contact",
    types.MessageMediaPoll: "poll",
    types.MessageMediaDice: "dice",
}


def _media_type(message: object) -> str | None:
    media = getattr(message, "media", None)
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None
    if isinstance(media, types.MessageMediaDocument) and media.document is not None:
        for attr in getattr(media.document, "attributes", []) or []:
            if isinstance(attr, types.DocumentAttributeSticker):
                return "sticker"
            if isinstance(attr, types.DocumentAttributeAnimated):
                return "gif"
            if isinstance(attr, types.DocumentAttributeAudio):
                return "voice" if attr.voice else "audio"
            if isinstance(attr, types.DocumentAttributeVideo):
                return "video_note" if attr.round_message else "video"
    return _MEDIA_NAMES.get(type(media), "other")


def to_stored(message: object, chat_id: int, tz: ZoneInfo) -> StoredMessage:
    """Convert a Telethon message into our storage model."""
    date = getattr(message, "date", None) or datetime.now(UTC)
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    sender = getattr(message, "sender", None)
    reply_to = getattr(message, "reply_to", None)
    return StoredMessage(
        chat_id=chat_id,
        message_id=message.id,  # type: ignore[attr-defined]
        date_utc=date.astimezone(UTC),
        local_day=date.astimezone(tz).date().isoformat(),
        sender_id=getattr(message, "sender_id", None),
        sender_name=display_title(sender) if sender is not None else None,
        text=getattr(message, "message", None) or "",
        is_outgoing=bool(getattr(message, "out", False)),
        reply_to_id=getattr(reply_to, "reply_to_msg_id", None),
        media_type=_media_type(message),
        is_service=isinstance(message, types.MessageService)
        or getattr(message, "action", None) is not None,
    )


class TelethonSource:
    """The `MessageSource` used in production (see ingest.py for the protocol)."""

    def __init__(self, client: TelegramClient, tz: ZoneInfo) -> None:
        self.client = client
        self.tz = tz

    async def list_chats(self) -> list[ChatInfo]:
        # Exclusions (service account, banks) are applied in ingest.select_chats.
        return await list_chats(self.client)

    async def latest_message_id(self, chat_id: int) -> int:
        msgs = await self.client.get_messages(chat_id, limit=1)
        return msgs[0].id if msgs else 0

    async def iter_messages(
        self, chat_id: int, *, min_id: int | None, since: datetime | None
    ) -> AsyncIterator[StoredMessage]:
        """Yield messages oldest -> newest.

        min_id: only ids strictly greater (incremental sync).
        since:  only messages after this time (first sync backfill window).
        """
        kwargs: dict = {"reverse": True}
        if min_id is not None:
            kwargs["min_id"] = min_id
        elif since is not None:
            kwargs["offset_date"] = since
        async for m in self.client.iter_messages(chat_id, **kwargs):
            yield to_stored(m, chat_id, self.tz)
