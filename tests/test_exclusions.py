import pytest

from tg_connector.exclusions import exclusion_reason
from tg_connector.telegram import ChatInfo


def chat(title: str, username: str | None = None, cid: int = 1, kind: str = "bot"):
    return ChatInfo(cid, kind, title, username, 0)


@pytest.mark.parametrize(
    "title,username,bank",
    [
        ("ПриватБанк", None, "PrivatBank"),
        ("Privat24 Bot", "privatbank_bot", "PrivatBank"),
        ("monobank", "monobank", "monobank"),
        ("Монобанк | Новини", None, "monobank"),
        ("Ощадбанк", "oschadbank_ua", "Oschadbank"),
        ("ПУМБ", None, "PUMB"),
        ("Райффайзен Банк", None, "Raiffeisen Bank"),
        ("Bank support", "raiffeisen_ua", "Raiffeisen Bank"),
        ("A-Bank", "abank24", "A-Bank"),
        ("А-Банк", None, "A-Bank"),
        ("Sense Bank", "sensebank_ua", "Sense Bank"),
        ("Укрсиббанк", None, "Ukrsibbank"),
        ("Укргазбанк", None, "Ukrgasbank"),
        ("OTP Bank Ukraine", None, "OTP Bank"),
    ],
)
def test_banks_are_excluded(title, username, bank):
    assert exclusion_reason(chat(title, username)) == f"bank: {bank}"


@pytest.mark.parametrize(
    "title,username",
    [
        ("Проєкт: впровадження нової CRM", None),
        ("Офіс — загальне", None),
        ("Walt (раніше Гаманець)", None),
        ("Банкет команди", None),        # contains "банк" but is not a bank
        ("Mono Coffee", "monocoffee"),   # "mono" alone is not monobank
        ("Abankir chat", None),          # "abank" inside another word
        ("Easy Start в інвестиціях", None),
    ],
)
def test_ordinary_chats_are_kept(title, username):
    assert exclusion_reason(chat(title, username, kind="group")) is None


def test_telegram_service_account():
    assert exclusion_reason(chat("Telegram", cid=777000, kind="dm")) == "Telegram service account"
