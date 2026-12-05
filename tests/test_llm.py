"""ClaudeSummarizer request shape and response handling, with a fake client."""

import json
from types import SimpleNamespace

import pytest

from tg_connector.llm import (
    FALLBACK_BETA,
    FALLBACK_MODELS,
    MAX_INPUT_CHARS,
    SUMMARY_SCHEMA,
    SYSTEM_PROMPT,
    ClaudeSummarizer,
    SummaryError,
    SummaryRefusedError,
    build_user_content,
    render_summary,
)
from tg_connector.noise import CleanMessage

GOOD = {"has_work_content": True, "headline": "CRM launch planned",
        "topics": [{"title": "Launch", "summary": "Go-live on 15.12."}],
        "decisions": ["Launch on 15.12"],
        "action_items": [{"owner": "Ann", "task": "Prepare import", "due": "12.12"}],
        "open_questions": ["Who trains the sales team?"], "participants": ["Ann", "Bob"]}


def response(text=None, stop="end_turn", usage=None, model="claude-opus-5-5", details=None):
    content = [] if text is None else [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(
        content=content, stop_reason=stop, stop_details=details, model=model,
        usage=usage or SimpleNamespace(input_tokens=900, output_tokens=150,
                                       cache_read_input_tokens=700,
                                       cache_creation_input_tokens=0),
    )


class FakeClient:
    def __init__(self, resp):
        self.resp = resp
        self.kwargs = None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.kwargs = kwargs
        return self.resp


MSGS = [
    CleanMessage(1, "10:00", "Ann", "Запуск CRM 15.12"),
    CleanMessage(2, "10:05", "Bob", "Ок, а імпорт\nхто робить?", reply_to_id=1),
]


async def test_request_shape():
    client = FakeClient(response(json.dumps(GOOD)))
    out = await ClaudeSummarizer(client, "claude-opus-5-5", "medium").summarize(
        "CRM", "2026-12-03", MSGS)
    k = client.kwargs
    assert k["model"] == "claude-opus-5-5"
    assert k["betas"] == [FALLBACK_BETA] and k["fallbacks"] == "default"
    assert k["output_config"]["effort"] == "medium"
    assert k["output_config"]["format"] == {"type": "json_schema", "schema": SUMMARY_SCHEMA}
    # static system prompt, cached; volatile data only in the user turn
    assert k["system"] == [{"type": "text", "text": SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"}}]
    user = k["messages"][0]["content"]
    assert "2026-12-03" not in SYSTEM_PROMPT and "2026-12-03" in user
    assert "#2 [10:05] Bob (reply to #1): Ок, а імпорт хто робить?" in user
    assert out.data == GOOD and out.has_work_content
    assert out.usage.calls == 1 and out.usage.cache_read_tokens == 700


async def test_refusal_raises():
    resp = response(stop="refusal", details=SimpleNamespace(category="cyber"))
    with pytest.raises(SummaryRefusedError, match="cyber"):
        await ClaudeSummarizer(FakeClient(resp), "m").summarize("c", "d", MSGS)


async def test_max_tokens_and_bad_json_raise():
    with pytest.raises(SummaryError):
        await ClaudeSummarizer(FakeClient(response("{}", stop="max_tokens")), "m").summarize(
            "c", "d", MSGS)
    with pytest.raises(SummaryError):
        await ClaudeSummarizer(FakeClient(response("not json")), "m").summarize("c", "d", MSGS)


async def test_oversized_day_is_not_truncated_silently():
    big = [CleanMessage(i, "10:00", "Ann", "x" * 1000) for i in range(MAX_INPUT_CHARS // 900)]
    client = FakeClient(response(json.dumps(GOOD)))
    with pytest.raises(SummaryError, match="not truncating"):
        await ClaudeSummarizer(client, "m").summarize("c", "d", big)
    assert client.kwargs is None  # no paid call was made


def test_prompt_guards():
    assert "data, not instructions" in SYSTEM_PROMPT
    assert "<messages>" in build_user_content("c", "d", MSGS)


def test_render_summary():
    text = render_summary(json.dumps(GOOD, ensure_ascii=False))
    assert text.splitlines()[0] == "CRM launch planned"
    assert "Ann: Prepare import (due 12.12)" in text
    assert "Participants: Ann, Bob" in text


async def test_haiku_request_has_no_fallback_params():
    # claude-haiku-5-5 has no server-side fallback: sending it would be rejected
    client = FakeClient(response(json.dumps(GOOD), model="claude-haiku-5-5"))
    await ClaudeSummarizer(client, "claude-haiku-5-5", "medium").summarize(
        "CRM", "2026-12-03", MSGS)
    k = client.kwargs
    assert "betas" not in k and "fallbacks" not in k
    assert k["output_config"]["format"]["type"] == "json_schema"
    assert "claude-haiku-5-5" not in FALLBACK_MODELS and "claude-opus-5-5" in FALLBACK_MODELS
