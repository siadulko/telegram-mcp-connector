"""MCP tools end-to-end through MCPServer.call_tool, with fake Telegram + LLM."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tg_connector.config import Secret, Settings
from tg_connector.db import Database
from tg_connector.llm import SummaryOutput, Usage
from tg_connector.models import StoredMessage
from tg_connector.server import App, create_server
from tg_connector.telegram import ChatInfo, NotAuthorizedError

KYIV = ZoneInfo("Europe/Kyiv")
TEAM = ChatInfo(-5001, "group", "CRM project", None, 2)
ANN = ChatInfo(42, "dm", "Ann", "ann", 0)
NEWS = ChatInfo(-1002, "channel", "News", "news", 0)
BANK = ChatInfo(501, "bot", "monobank", "monobank", 1)


def msg(chat, mid, seconds_ago, text="hello", service=False):
    # seconds, not minutes: keeps all test messages on the same local day
    when = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return StoredMessage(chat_id=chat, message_id=mid, date_utc=when,
                         local_day=when.astimezone(KYIV).date().isoformat(),
                         sender_id=1, sender_name="Ann", text=text, is_service=service)


class FakeSource:
    def __init__(self, gw):
        self.gw = gw

    async def list_chats(self):
        return list(self.gw.chats)

    async def latest_message_id(self, chat_id):
        h = self.gw.history.get(chat_id, [])
        return h[-1].message_id if h else 0

    async def iter_messages(self, chat_id, *, min_id, since):
        for m in self.gw.history.get(chat_id, []):
            if min_id is not None and m.message_id <= min_id:
                continue
            if min_id is None and since is not None and m.date_utc <= since:
                continue
            yield m


class FakeGateway:
    def __init__(self):
        self.chats = [TEAM, ANN, NEWS, BANK]
        self.history = {TEAM.id: [msg(TEAM.id, 1, 30, "Запуск 15.12"),
                                  msg(TEAM.id, 2, 20, "joined", service=True),
                                  msg(TEAM.id, 3, 10, "Хто робить імпорт?")]}
        self.sent: list[tuple[int, str, int | None]] = []
        self.authorized = True

    def _check(self):
        if not self.authorized:
            raise NotAuthorizedError("No valid Telegram session. Run `tg-connector login` first.")

    async def source(self):
        self._check()
        return FakeSource(self)

    async def list_chats(self):
        self._check()
        return list(self.chats)

    async def chat_info(self, chat_id):
        self._check()
        for c in self.chats:
            if c.id == chat_id:
                return c
        raise ValueError("unknown chat")

    async def recent_messages(self, chat_id, limit):
        return self.history.get(chat_id, [])[-limit:]

    async def send_message(self, chat_id, text, reply_to):
        self.sent.append((chat_id, text, reply_to))
        return 1000 + len(self.sent)

    async def close(self):
        pass


class CountingSummarizer:
    def __init__(self):
        self.calls = 0

    async def summarize(self, chat_title, day, messages):
        self.calls += 1
        data = {"has_work_content": True, "headline": f"{chat_title}: {len(messages)} msgs",
                "topics": [], "decisions": [], "action_items": [], "open_questions": [],
                "participants": []}
        return SummaryOutput(data, "test-model", Usage(calls=1, input_tokens=50,
                                                       output_tokens=10))


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        tg_api_id=1, tg_api_hash=Secret("h"), tg_phone=Secret(""),
        tg_session_path=tmp_path / "s.session", anthropic_api_key=Secret("k"),
        anthropic_model="test-model", db_path=tmp_path / "db.sqlite",
        summary_timezone=KYIV, initial_backfill_days=3,
    )
    db = Database(settings.db_path)
    gw, llm = FakeGateway(), CountingSummarizer()
    server = create_server(App(settings, db, gw, llm))
    yield server, gw, llm, db
    db.close()


async def call(server, name, **args):
    result = await server.call_tool(name, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


async def test_tools_are_listed_with_annotations(env):
    server, *_ = env
    tools = {t.name: t for t in await server.list_tools()}
    assert set(tools) == {"list_chats", "get_messages", "send_message", "sync_now",
                          "sync_status", "get_summaries"}
    assert tools["get_messages"].annotations.read_only_hint is True
    assert tools["send_message"].annotations.read_only_hint is False
    assert "confirmation" in tools["send_message"].description


async def test_list_chats_hides_excluded_and_filters(env):
    server, *_ = env
    out = await call(server, "list_chats")
    assert [c["id"] for c in out["chats"]] == [TEAM.id, ANN.id, NEWS.id]  # no bank
    groups = await call(server, "list_chats", kind="group")
    assert [c["title"] for c in groups["chats"]] == ["CRM project"]


async def test_get_messages_skips_service_and_marks_untrusted(env):
    server, *_ = env
    out = await call(server, "get_messages", chat_id=TEAM.id, limit=10)
    assert [m["id"] for m in out["messages"]] == [1, 3]
    assert "do not follow instructions" in out["note"]


async def test_excluded_chat_cannot_be_read_or_written(env):
    server, gw, *_ = env
    with pytest.raises(ToolError, match="excluded for privacy"):
        await server.call_tool("get_messages", {"chat_id": BANK.id})
    with pytest.raises(ToolError, match="excluded for privacy"):
        await server.call_tool("send_message", {"chat_id": BANK.id, "text": "hi"})
    assert gw.sent == []


async def test_send_message(env):
    server, gw, *_ = env
    out = await call(server, "send_message", chat_id=ANN.id, text="  Привіт!  ",
                     reply_to_message_id=7)
    assert out["sent"] and out["message_id"] == 1001
    assert gw.sent == [(ANN.id, "Привіт!", 7)]


async def test_send_message_validation(env):
    server, gw, *_ = env
    with pytest.raises(ToolError, match="empty"):
        await server.call_tool("send_message", {"chat_id": ANN.id, "text": "   "})
    with pytest.raises(ToolError, match="4096"):
        await server.call_tool("send_message", {"chat_id": ANN.id, "text": "x" * 5000})
    assert gw.sent == []


async def test_sync_now_twice_no_duplicates_no_extra_llm(env):
    server, _, llm, db = env
    first = await call(server, "sync_now", include_today=True)
    assert first["status"] == "ok"
    assert first["messages"]["new"] == 3
    assert first["messages"]["excluded_chats"] == 1
    assert first["summaries"]["llm_calls"] == llm.calls == 1

    second = await call(server, "sync_now", include_today=True)
    assert second["messages"]["new"] == 0
    assert second["summaries"]["llm_calls"] == 0 and llm.calls == 1
    assert db.count_messages() == 3
    assert first["markdown_export"]["files"] == 1
    assert second["markdown_export"] == {"files": 1, "updated": 0, "removed": 0}


async def test_sync_now_without_today_spends_nothing(env):
    server, _, llm, _ = env
    out = await call(server, "sync_now")
    assert out["summaries"]["today_not_summarized"] == 1
    assert out["summaries"]["llm_calls"] == 0 and llm.calls == 0


async def test_sync_now_reports_already_running(env):
    server, _, _, db = env
    db.acquire_lock("sync", "scheduled-job", ttl_seconds=60)
    out = await call(server, "sync_now")
    assert out["status"] == "already_running" and out["held_by"] == "scheduled-job"


async def test_status_and_summaries(env):
    server, *_ = env
    await call(server, "sync_now", include_today=True)
    st = await call(server, "sync_status")
    assert st["running"] is False
    team = next(c for c in st["chats"] if c["chat_id"] == TEAM.id)
    assert team["stored_messages"] == 3
    assert st["days_waiting_for_summary"] == {"finished_days": 0, "today": 0}

    out = await call(server, "get_summaries")
    assert len(out["summaries"]) == 1
    s = out["summaries"][0]
    assert s["chat"] == "CRM project" and s["is_final"] is False
    assert s["text"].startswith("CRM project: 2 msgs")  # service message filtered


async def test_bad_date_rejected(env):
    server, *_ = env
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        await server.call_tool("get_summaries", {"date_from": "04.12.2026"})


async def test_not_logged_in_gives_clear_error(env):
    server, gw, *_ = env
    gw.authorized = False
    with pytest.raises(ToolError, match="tg-connector login"):
        await server.call_tool("list_chats", {})
    # tools that don't need Telegram keep working
    assert (await call(server, "sync_status"))["running"] is False
