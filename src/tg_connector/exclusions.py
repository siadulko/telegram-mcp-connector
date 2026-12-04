"""Chats that are never synced, whatever SYNC_CHATS / SYNC_KINDS say.

They carry sensitive personal data (login codes, balances, card operations)
and nothing work-related, so they must never reach the DB or the LLM.

Banks are matched by name patterns on the chat title AND username rather than
by exact handles: banks run several bots/channels (support, news, regional)
and rename them, so a fixed handle list would silently miss some. Patterns use
word boundaries so ordinary words don't trigger them; for an exclusion list a
rare false positive is the safe failure mode.
"""

from __future__ import annotations

import re

from .telegram import TELEGRAM_SERVICE_USER_ID, ChatInfo

# Telegram's own service account (delivers login codes).
EXCLUDED_IDS = frozenset({TELEGRAM_SERVICE_USER_ID})

# 10 largest retail banks in Ukraine, Latin + Cyrillic spellings.
_BANK_PATTERNS = {
    "PrivatBank": r"privat\s*bank|privat24|privatbot|приват\s*банк|приват24",
    "monobank": r"monobank|монобанк",
    "Oschadbank": r"oschad\s*bank|oschadbank|ощад\s*банк|ощадбанк",
    "PUMB": r"\bpumb\b|\bпумб\b",
    "Raiffeisen Bank": r"raiffeisen|райфф?айзен",
    "A-Bank": r"\ba-?bank\b|\bа-?банк\b",
    "Sense Bank": r"sense\s*bank|сенс\s*банк",
    "Ukrsibbank": r"ukrsib|укрсиб",
    "Ukrgasbank": r"ukrga[sz]\s*bank|укргаз\s*банк",
    "OTP Bank": r"\botp\s*bank\b|\bотп\s*банк\b",
}
_BANK_RE = {name: re.compile(p, re.IGNORECASE) for name, p in _BANK_PATTERNS.items()}


def exclusion_reason(chat: ChatInfo) -> str | None:
    """Why this chat is excluded, or None if it may be synced."""
    if chat.id in EXCLUDED_IDS:
        return "Telegram service account"
    haystack = f"{chat.title} {chat.username or ''}"
    for bank, rx in _BANK_RE.items():
        if rx.search(haystack):
            return f"bank: {bank}"
    return None
