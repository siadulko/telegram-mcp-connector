from pathlib import Path

import pytest
from telethon.tl import types

from tg_connector.config import ConfigError, Secret, Settings
from tg_connector.telegram import _session_base, _session_file, classify, display_title

PHOTO = types.ChatPhotoEmpty()


@pytest.mark.parametrize(
    "entity,kind",
    [
        (types.User(id=1, first_name="Ann"), "dm"),
        (types.User(id=2, bot=True, first_name="Helper"), "bot"),
        (types.Chat(id=3, title="Team", photo=PHOTO, participants_count=5, date=None, version=1),
         "group"),
        (types.Channel(id=4, title="Dev", photo=PHOTO, date=None, megagroup=True), "supergroup"),
        (types.Channel(id=5, title="News", photo=PHOTO, date=None, broadcast=True), "channel"),
        (types.ChatForbidden(id=6, title="Gone"), None),
    ],
)
def test_classify(entity, kind):
    assert classify(entity) == kind


def test_display_title():
    assert display_title(types.User(id=1, first_name="Ann", last_name="Lee")) == "Ann Lee"
    assert display_title(types.User(id=1, username="ann")) == "@ann"
    assert display_title(types.User(id=1, deleted=True)) == "Deleted Account"
    assert display_title(types.Channel(id=4, title="Dev", photo=PHOTO, date=None)) == "Dev"


@pytest.mark.parametrize(
    "configured,base,file",
    [
        ("data/telegram.session", "data/telegram", "data/telegram.session"),
        ("data/telegram", "data/telegram", "data/telegram.session"),
    ],
)
def test_session_paths(configured, base, file):
    assert _session_base(Path(configured)) == base
    assert _session_file(Path(configured)) == Path(file)


def test_login_requires_phone(tmp_path):
    import asyncio

    from tg_connector.telegram import interactive_login

    s = Settings(
        tg_api_id=1, tg_api_hash=Secret("h"), tg_phone=Secret(""),
        tg_session_path=tmp_path / "s.session", anthropic_api_key=Secret(""),
        anthropic_model="m", db_path=tmp_path / "db",
    )
    with pytest.raises(ConfigError):
        asyncio.run(interactive_login(s))
