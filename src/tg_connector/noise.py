"""Cheap, deterministic noise filter that runs BEFORE the LLM.

Everything dropped here costs nothing. A day that is empty after filtering is
stored as an "empty" summary without any LLM call.

What counts as noise:
  * service messages (joins, pins, title changes)
  * media with no caption that carries no summarizable content:
    stickers, GIFs, dice, voice/video notes, audio
  * short acknowledgements and reactions: "ок", "+", "дякую", "👍", "))" ...

Media that may matter ("here is the contract" + a document, a photo of a
whiteboard, a poll) is kept as a short placeholder like "[document]".

Judging what is work-relevant beyond this is left to the LLM (see the prompt).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

DROP_MEDIA_WITHOUT_TEXT = frozenset(
    {"sticker", "gif", "dice", "voice", "video_note", "audio"}
)
KEEP_MEDIA_AS_PLACEHOLDER = frozenset(
    {"photo", "video", "document", "link", "poll", "location", "contact", "other"}
)

# Lower-cased, punctuation/emoji stripped. Ukrainian, Russian, English.
# Deliberately NOT here: yes/no words ("так", "ні", "да", "добре", "yes"):
# as a reply to a question they are a decision, which the summary must keep.
ACKS = frozenset({
    # acknowledgements
    "ok", "okay", "okey", "k", "kk", "ок", "окей", "оке", "ага", "угу",
    "норм", "нормально", "ясно", "зрозуміло", "понятно", "понял", "поняв", "зрозумів",
    # thanks
    "дякую", "спасибо", "спс", "дяк", "thanks", "thx", "ty",
    "thank you", "дякую дуже", "дуже дякую", "спасибо большое",
    # laughter
    "lol", "лол", "хаха", "haha", "ахах", "ахаха", "хахаха",
})

_ALNUM = re.compile(r"[\w]", re.UNICODE)
_STRIP = re.compile(r"[^\w\s]", re.UNICODE)


@dataclass(frozen=True)
class CleanMessage:
    message_id: int
    time_local: str  # HH:MM
    sender: str
    text: str
    reply_to_id: int | None = None


def _is_only_symbols(text: str) -> bool:
    """True for '👍', '))', '+++', '!!!', '...' and similar."""
    return not _ALNUM.search(text)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    text = _STRIP.sub(" ", text)
    return " ".join(text.split())


def is_noise_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if _is_only_symbols(stripped):
        return True
    norm = _normalize(stripped)
    if not norm:
        return True
    if norm in ACKS:
        return True
    # "ок, дякую" / "+1 ок": every word is an ack or a number-like token
    words = norm.split()
    return len(words) <= 3 and all(w in ACKS or w.isdigit() for w in words)


def clean_message(row: Mapping[str, Any], time_local: str) -> CleanMessage | None:
    """Return the message in LLM-ready form, or None if it is noise."""
    if row["is_service"]:
        return None
    text = (row["text"] or "").strip()
    media = row["media_type"]

    if not text:
        if media in DROP_MEDIA_WITHOUT_TEXT or media is None:
            return None
        text = f"[{media}]"
    elif is_noise_text(text):
        return None
    elif media in KEEP_MEDIA_AS_PLACEHOLDER:
        text = f"[{media}] {text}"

    sender = row["sender_name"] or ("me" if row["is_outgoing"] else "unknown")
    return CleanMessage(
        message_id=row["message_id"],
        time_local=time_local,
        sender=sender,
        text=text,
        reply_to_id=row["reply_to_id"],
    )


def filter_noise(
    rows: Iterable[Mapping[str, Any]], local_times: Mapping[int, str]
) -> tuple[list[CleanMessage], int]:
    """Returns (kept messages, number dropped)."""
    kept: list[CleanMessage] = []
    dropped = 0
    for row in rows:
        msg = clean_message(row, local_times.get(row["message_id"], "--:--"))
        if msg is None:
            dropped += 1
        else:
            kept.append(msg)
    return kept, dropped
