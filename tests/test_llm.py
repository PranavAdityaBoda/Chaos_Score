"""Provider adapters: request shapes, reply parsing and raw round-trips. No network."""

import json
from pathlib import Path

import httpx
import pytest
from anthropic.types.beta import BetaMessage

from chaos_score import llm
from chaos_score.llm import LLMError, ToolSpec

TOOLS = [
    ToolSpec(
        "read_file",
        "Read a file.",
        {
            "title": "ReadFile",
            "type": "object",
            "properties": {"path": {"title": "Path", "type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )
]
SYSTEM = "You plan chaos experiments."


def history(raw: dict) -> list[dict]:
    """user -> assistant tool call -> tool result."""
    return [
        {"role": "user", "text": "Plan this repo."},
        {
            "role": "assistant",
            "text": "Reading the compose file.",
            "tool_calls": [{"id": "call-1", "name": "read_file", "args": {"path": "compose.yml"}}],
            "raw": raw,
        },
        {
            "role": "tool",
            "results": [{"id": "call-1", "name": "read_file", "content": "services: {}"}],
        },
    ]


FOREIGN = {"provider": "someone-else", "data": {"anything": True}}


def transport(reply: dict, seen: list) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request, json.loads(request.content)))
        return httpx.Response(200, json=reply)

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- Gemini -----------------------------------------------------------------------------------

GEMINI_REPLY = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [
                    {"text": "Let me look."},
                    {
                        "functionCall": {"id": "fc-9", "name": "read_file", "args": {"path": "a"}},
                        "thoughtSignature": "sig==",
                    },
                ],
            },
            "finishReason": "STOP",
        }
    ],
    "usageMetadata": {
        "promptTokenCount": 1000,
        "candidatesTokenCount": 100,
        "thoughtsTokenCount": 50,
    },
}


def test_gemini_request_shape_rebuilds_a_foreign_turn(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen: list = []

    llm.gemini("gemini-4-hydrogen", SYSTEM, history(FOREIGN), TOOLS, transport(GEMINI_REPLY, seen))

    request, body = seen[0]
    assert str(request.url).endswith("/models/gemini-4-hydrogen:generateContent")
    assert request.headers["x-goog-api-key"] == "test-key"
    assert body["systemInstruction"] == {"parts": [{"text": SYSTEM}]}
    assert body["contents"][1] == {
        "role": "model",
        "parts": [
            {"text": "Reading the compose file."},
            {"functionCall": {"name": "read_file", "args": {"path": "compose.yml"}}},
        ],
    }
    assert body["contents"][2]["parts"][0]["functionResponse"] == {
        "name": "read_file",
        "response": {"result": "services: {}"},
        "id": "call-1",
    }
    declaration = body["tools"][0]["functionDeclarations"][0]
    assert declaration["parameters"] == {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }


def test_gemini_reply_keeps_the_thought_signature_for_the_next_call(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    reply = llm.gemini(
        "gemini-4-hydrogen", SYSTEM, history(FOREIGN)[:1], TOOLS, transport(GEMINI_REPLY, [])
    )

    assert reply.tool_calls == [{"id": "fc-9", "name": "read_file", "args": {"path": "a"}}]
    assert (reply.input_tokens, reply.output_tokens) == (1000, 150)
    assert reply.dollars == pytest.approx((1000 * 1.5 + 150 * 7.5) / 1e6)

    seen: list = []
    next_history = [*history(FOREIGN)[:1], reply.as_message()]
    llm.gemini("gemini-4-hydrogen", SYSTEM, next_history, TOOLS, transport(GEMINI_REPLY, seen))
    assert seen[0][1]["contents"][1] == GEMINI_REPLY["candidates"][0]["content"]


def test_gemini_call_without_an_id_gets_one_that_is_not_sent_back(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    no_id = json.loads(json.dumps(GEMINI_REPLY))
    del no_id["candidates"][0]["content"]["parts"][1]["functionCall"]["id"]
    reply = llm.gemini("m", SYSTEM, history(FOREIGN)[:1], TOOLS, transport(no_id, []))
    call = reply.tool_calls[0]
    assert call["id"].startswith(llm.GENERATED_ID)

    seen: list = []
    result = {"role": "tool", "results": [{"id": call["id"], "name": "read_file", "content": "x"}]}
    llm.gemini(
        "m",
        SYSTEM,
        [*history(FOREIGN)[:1], reply.as_message(), result],
        TOOLS,
        transport(GEMINI_REPLY, seen),
    )
    assert "id" not in seen[0][1]["contents"][2]["parts"][0]["functionResponse"]


# --- Groq -------------------------------------------------------------------------------------

GROQ_REPLY = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "reasoning": "internal",
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a"}'},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ],
    "usage": {"prompt_tokens": 2000, "completion_tokens": 40},
}


def test_groq_request_shape_rebuilds_a_foreign_turn(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    seen: list = []

    llm.groq("openai/gpt-oss-120b", SYSTEM, history(FOREIGN), TOOLS, transport(GROQ_REPLY, seen))

    request, body = seen[0]
    assert str(request.url) == llm.GROQ_URL
    assert request.headers["authorization"] == "Bearer gsk-test"
    assert body["messages"][0] == {"role": "system", "content": SYSTEM}
    assert body["messages"][2]["tool_calls"][0]["function"] == {
        "name": "read_file",
        "arguments": '{"path": "compose.yml"}',
    }
    assert body["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "name": "read_file",
        "content": "services: {}",
    }
    assert body["tool_choice"] == "auto"


def test_groq_reply_drops_reasoning_and_reports_bad_arguments(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    bad = json.loads(json.dumps(GROQ_REPLY))
    bad["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{not json"

    reply = llm.groq("openai/gpt-oss-120b", SYSTEM, history(FOREIGN)[:1], TOOLS, transport(bad, []))

    assert "reasoning" not in reply.raw["data"]
    assert reply.tool_calls[0]["args"] == {"_unparsed_arguments": "{not json"}
    assert reply.dollars == pytest.approx((2000 * 0.33 + 40 * 0.71) / 1e6)


def test_rest_errors_become_llm_errors(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401, text="no")))

    with pytest.raises(LLMError, match="401"):
        llm.groq("m", SYSTEM, history(FOREIGN)[:1], TOOLS, client)


# --- Claude -----------------------------------------------------------------------------------

CLAUDE_REPLY = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": "Reading."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a"}},
    ],
    "stop_reason": "tool_use",
    "usage": {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": 0,
    },
}


class FakeAnthropic:
    def __init__(self):
        self.calls: list[dict] = []
        self.beta = self
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs)))
        return BetaMessage.model_validate(CLAUDE_REPLY)


def test_claude_request_settings_and_rebuilt_turns():
    client = FakeAnthropic()

    llm.claude("claude-sonnet-5-5", SYSTEM, history(FOREIGN), TOOLS, client)

    call = client.calls[0]
    assert call["output_config"] == {"effort": "medium"}
    assert call["fallbacks"] == "default"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert "tool_choice" not in call and "thinking" not in call
    assert call["messages"][1]["content"] == [
        {"type": "text", "text": "Reading the compose file."},
        {"type": "tool_use", "id": "call-1", "name": "read_file", "input": {"path": "compose.yml"}},
    ]
    assert call["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "call-1", "content": "services: {}"}
    ]
    assert call["tools"][0]["input_schema"] == TOOLS[0].parameters


def test_claude_reply_returns_thinking_blocks_unchanged_on_the_next_call():
    client = FakeAnthropic()
    reply = llm.claude("claude-sonnet-5-5", SYSTEM, history(FOREIGN)[:1], TOOLS, client)

    assert reply.tool_calls == [{"id": "toolu_1", "name": "read_file", "args": {"path": "a"}}]
    assert reply.input_tokens == 1100
    assert reply.dollars == pytest.approx(((100 + 1250) * 2 + 20 * 10) / 1e6)

    llm.claude(
        "claude-sonnet-5-5", SYSTEM, [*history(FOREIGN)[:1], reply.as_message()], TOOLS, client
    )
    assert client.calls[1]["messages"][1]["content"] == CLAUDE_REPLY["content"]


# --- selection --------------------------------------------------------------------------------


@pytest.fixture
def no_keys(monkeypatch):
    for name in (
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "CHAOS_PROVIDER",
        "CHAOS_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_choose_picks_the_first_provider_with_a_key(no_keys, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")

    chosen = llm.choose()

    assert (chosen.provider, chosen.model) == ("groq", "openai/gpt-oss-120b")


def test_choose_honours_explicit_provider_and_model(no_keys, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("CHAOS_MODEL", "gemini-4-neon")

    assert llm.choose("gemini").model == "gemini-4-neon"


def test_choose_without_any_key_names_the_variables(no_keys):
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY, GEMINI_API_KEY, GROQ_API_KEY"):
        llm.choose()


def test_choose_rejects_a_rest_provider_without_its_key(no_keys):
    with pytest.raises(LLMError, match="GEMINI_API_KEY is not set"):
        llm.choose("gemini")


def test_unknown_model_has_no_price():
    assert llm.price("groq", "some/new-model", 100, 100) is None


def test_load_dotenv_does_not_override(tmp_path: Path, no_keys, monkeypatch):
    monkeypatch.setenv("CHAOS_MODEL", "already-set")
    (tmp_path / ".env").write_text("# comment\nGROQ_API_KEY='gsk-1'\nCHAOS_MODEL=other\nEMPTY=\n")

    llm.load_dotenv(tmp_path / ".env")

    import os

    assert os.environ["GROQ_API_KEY"] == "gsk-1"
    assert os.environ["CHAOS_MODEL"] == "already-set"
    assert "EMPTY" not in os.environ
    monkeypatch.delenv("GROQ_API_KEY")
