import pytest

from tg_connector.noise import clean_message, filter_noise, is_noise_text


def row(mid=1, text="", media=None, service=False, sender="Ann", out=False, reply=None):
    return {"message_id": mid, "text": text, "media_type": media, "is_service": service,
            "sender_name": sender, "is_outgoing": out, "reply_to_id": reply}


@pytest.mark.parametrize(
    "text",
    ["ок", "Ok!", "+", "+++", "👍", "))", "...", "дякую", "Дякую!", "спасибо", "thanks",
     "ок, дякую", "лол", "ахаха", "  ", "🔥🔥🔥"],
)
def test_noise_texts(text):
    assert is_noise_text(text)


@pytest.mark.parametrize(
    "text",
    ["Так", "ні", "Добре", "yes", "Деплой у п'ятницю", "+1 до ідеї з CRM, але треба бюджет",
     "ок, але після 15:00", "Дедлайн 12.12"],
)
def test_meaningful_texts_kept(text):
    # yes/no answers are decisions, not noise
    assert not is_noise_text(text)


def test_service_and_media_only_noise_dropped():
    assert clean_message(row(text="joined", service=True), "10:00") is None
    for media in ("sticker", "gif", "dice", "voice", "video_note", "audio"):
        assert clean_message(row(media=media), "10:00") is None


def test_media_kept_as_placeholder():
    assert clean_message(row(media="document"), "10:00").text == "[document]"
    assert clean_message(row(text="ТЗ v2", media="document"), "10:00").text == "[document] ТЗ v2"
    # a caption on a sticker-like media is still judged as text
    assert clean_message(row(text="ок", media="photo"), "10:00") is None


def test_sender_fallbacks_and_reply():
    m = clean_message(row(text="Привіт команда, план на день", sender=None, out=True, reply=5),
                      "09:15")
    assert m.sender == "me" and m.reply_to_id == 5 and m.time_local == "09:15"


def test_filter_counts():
    rows = [row(1, "План: запуск CRM 15.12"), row(2, "+"), row(3, media="sticker"),
            row(4, "Хто робить імпорт?")]
    kept, dropped = filter_noise(rows, {1: "10:00", 4: "10:05"})
    assert [m.message_id for m in kept] == [1, 4]
    assert dropped == 2
    assert kept[1].time_local == "10:05"
