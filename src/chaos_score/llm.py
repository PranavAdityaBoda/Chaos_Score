"""Model providers behind one function shape: complete(system, messages, tools) -> Reply.

The conversation is kept in a provider-neutral form (plain dicts, so state.json is plain JSON):

    {"role": "user", "text": "..."}
    {"role": "assistant", "text": "...", "tool_calls": [{"id", "name", "args"}],
     "raw": {"provider": "claude", "data": <the provider's own assistant message>}}
    {"role": "tool", "results": [{"id", "name", "content"}]}

Assistant turns are sent back exactly as the provider returned them (`raw`): Claude's thinking
blocks and Gemini's thought signatures must be returned unchanged. A turn from another provider
(after a resume with a different --provider) is rebuilt from `text` and `tool_calls`.
"""

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

Message = dict[str, Any]


class LLMError(Exception):
    """The provider failed or isn't configured. The message is meant for the user."""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema of an object with simple properties


@dataclass
class Reply:
    text: str
    tool_calls: list[dict[str, Any]]
    raw: dict[str, Any]
    input_tokens: int
    output_tokens: int
    stop: str
    dollars: float | None = None  # None when the model's price isn't known

    def as_message(self) -> Message:
        return {
            "role": "assistant",
            "text": self.text,
            "tool_calls": self.tool_calls,
            "raw": self.raw,
        }


Complete = Callable[[str, list[Message], list[ToolSpec]], Reply]


@dataclass
class Provider:
    name: str
    key_env: str
    default_model: str
    # model -> (input, output) dollars per million tokens
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)


PROVIDERS = {
    "claude": Provider(
        "claude",
        "ANTHROPIC_API_KEY",
        "claude-sonnet-5-5",
        {
            "claude-sonnet-5-5": (2.0, 10.0),
            "claude-opus-5-5": (4.0, 20.0),
            "claude-haiku-5-5": (0.10, 0.50),
        },
    ),
    "gemini": Provider(
        "gemini",
        "GEMINI_API_KEY",
        "gemini-4-hydrogen",
        {
            "gemini-4-hydrogen": (1.50, 7.50),
            "gemini-4-neon": (3.0, 15.0),
            "gemini-4-carbon": (4.0, 20.0),
        },
    ),
    "groq": Provider(
        "groq",
        "GROQ_API_KEY",
        "openai/gpt-oss-120b",
        {
            "openai/gpt-oss-120b": (0.33, 0.71),
            "openai/gpt-oss-20b": (0.17, 0.36),
        },
    ),
}


@dataclass
class LLM:
    provider: str
    model: str
    complete: Complete


def load_dotenv(path: Path) -> None:
    """KEY=VALUE lines from a .env file, without overriding variables that are already set."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        key, eq, value = line.strip().partition("=")
        if eq and key and not key.startswith("#") and value:
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def choose(provider: str | None = None, model: str | None = None) -> LLM:
    """The named provider, or the first one whose API key is set (claude, gemini, groq)."""
    provider = provider or os.environ.get("CHAOS_PROVIDER")
    if provider is None:
        provider = next((p.name for p in PROVIDERS.values() if os.environ.get(p.key_env)), None)
        if provider is None:
            keys = ", ".join(p.key_env for p in PROVIDERS.values())
            raise LLMError(f"no model provider configured: set one of {keys} (or use --provider)")
    if provider not in PROVIDERS:
        raise LLMError(f"unknown provider {provider!r}; choose from {', '.join(PROVIDERS)}")
    spec = PROVIDERS[provider]
    model = model or os.environ.get("CHAOS_MODEL") or spec.default_model
    if provider != "claude" and not os.environ.get(spec.key_env):
        raise LLMError(f"{spec.key_env} is not set")  # Claude can also use an `ant auth` profile
    adapter = {"claude": claude, "gemini": gemini, "groq": groq}[provider]

    def complete(system: str, messages: list[Message], tools: list[ToolSpec]) -> Reply:
        return adapter(model, system, messages, tools)

    return LLM(provider, model, complete)


def price(provider: str, model: str, tokens_in: float, tokens_out: float) -> float | None:
    rates = PROVIDERS[provider].prices.get(model)
    if rates is None:
        return None
    return (tokens_in * rates[0] + tokens_out * rates[1]) / 1_000_000


def _own_raw(message: Message, provider: str) -> Any:
    raw = message.get("raw") or {}
    return raw.get("data") if raw.get("provider") == provider else None


# --- Claude (official SDK) --------------------------------------------------------------------


def claude(
    model: str, system: str, messages: list[Message], tools: list[ToolSpec], client: Any = None
) -> Reply:
    import anthropic

    client = client or anthropic.Anthropic(max_retries=4, timeout=600)
    native: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "user":
            native.append({"role": "user", "content": m["text"]})
        elif m["role"] == "assistant":
            content = _own_raw(m, "claude")
            if content is None:
                content = [{"type": "text", "text": m["text"]}] if m["text"] else []
                content += [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                    for c in m["tool_calls"]
                ]
            native.append({"role": "assistant", "content": content})
        else:
            native.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"]}
                        for r in m["results"]
                    ],
                }
            )

    try:
        response = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            messages=native,
            tools=[
                {"name": t.name, "description": t.description, "input_schema": t.parameters}
                for t in tools
            ],
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},  # the history is resent every step
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # on a policy decline, rerun on a fallback model
        )
    except anthropic.APIError as exc:
        raise LLMError(f"Claude API error: {exc}") from None

    usage = response.usage
    cache_write = usage.cache_creation_input_tokens or 0
    cache_read = usage.cache_read_input_tokens or 0
    tokens_in = usage.input_tokens + cache_write + cache_read
    # Cache writes cost 1.25x and reads 0.1x the input price.
    billed_in = usage.input_tokens + 1.25 * cache_write + 0.1 * cache_read
    return Reply(
        text="".join(b.text for b in response.content if b.type == "text"),
        tool_calls=[
            {"id": b.id, "name": b.name, "args": b.input}
            for b in response.content
            if b.type == "tool_use"
        ],
        raw={"provider": "claude", "data": [b.to_dict() for b in response.content]},
        input_tokens=tokens_in,
        output_tokens=usage.output_tokens,
        stop=response.stop_reason or "",
        dollars=price("claude", model, billed_in, usage.output_tokens),
    )


# --- REST providers ---------------------------------------------------------------------------


def _post(url: str, body: dict[str, Any], headers: dict[str, str], client: httpx.Client | None):
    """POST with retries on 429 and 5xx. Returns the JSON body."""
    own = client is None
    client = client or httpx.Client(timeout=600)
    try:
        for attempt in range(5):
            try:
                response = client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                if attempt == 4:
                    raise LLMError(f"cannot reach {url}: {exc}") from None
                time.sleep(2**attempt)
                continue
            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt < 4:
                time.sleep(float(response.headers.get("retry-after") or 2**attempt))
                continue
            if response.status_code >= 400:
                raise LLMError(f"{url} returned {response.status_code}: {response.text[:500]}")
            return response.json()
    finally:
        if own:
            client.close()
    raise AssertionError("unreachable")


def _schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Keep only the JSON schema keywords every provider accepts."""
    keep = {"type", "description", "enum", "required", "items", "properties"}
    out = {k: v for k, v in schema.items() if k in keep}
    if "properties" in out:
        out["properties"] = {k: _schema(v) for k, v in out["properties"].items()}
    if "items" in out:
        out["items"] = _schema(out["items"])
    return out


GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GENERATED_ID = "generated-"  # prefix for ids we made up because the model sent none


def gemini(
    model: str,
    system: str,
    messages: list[Message],
    tools: list[ToolSpec],
    client: httpx.Client | None = None,
) -> Reply:
    contents: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "user":
            contents.append({"role": "user", "parts": [{"text": m["text"]}]})
        elif m["role"] == "assistant":
            content = _own_raw(m, "gemini")
            if content is None:
                parts: list[dict[str, Any]] = [{"text": m["text"]}] if m["text"] else []
                parts += [
                    {"functionCall": {"name": c["name"], "args": c["args"]}}
                    for c in m["tool_calls"]
                ]
                content = {"role": "model", "parts": parts}
            contents.append(content)
        else:
            parts = []
            for r in m["results"]:
                response = {"name": r["name"], "response": {"result": r["content"]}}
                if not r["id"].startswith(GENERATED_ID):
                    response["id"] = r["id"]
                parts.append({"functionResponse": response})
            contents.append({"role": "user", "parts": parts})

    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parameters": _schema(t.parameters),
                    }
                    for t in tools
                ]
            }
        ],
    }
    key = os.environ.get("GEMINI_API_KEY", "")
    data = _post(GEMINI_URL.format(model=model), body, {"x-goog-api-key": key}, client)

    candidate = (data.get("candidates") or [{}])[0]
    content = candidate.get("content") or {"role": "model", "parts": []}
    parts = content.get("parts") or []
    calls = []
    for i, part in enumerate(p["functionCall"] for p in parts if "functionCall" in p):
        call_id = part.get("id") or f"{GENERATED_ID}{i}"
        calls.append({"id": call_id, "name": part["name"], "args": part.get("args") or {}})
    usage = data.get("usageMetadata") or {}
    tokens_in = usage.get("promptTokenCount", 0)
    tokens_out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    return Reply(
        text="".join(p.get("text", "") for p in parts if not p.get("thought")),
        tool_calls=calls,
        raw={"provider": "gemini", "data": content},
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        stop=candidate.get("finishReason", "")
        or data.get("promptFeedback", {}).get("blockReason", ""),
        dollars=price("gemini", model, tokens_in, tokens_out),
    )


GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


def groq(
    model: str,
    system: str,
    messages: list[Message],
    tools: list[ToolSpec],
    client: httpx.Client | None = None,
) -> Reply:
    native: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        if m["role"] == "user":
            native.append({"role": "user", "content": m["text"]})
        elif m["role"] == "assistant":
            message = _own_raw(m, "groq")
            if message is None:
                message = {"role": "assistant", "content": m["text"] or None}
                if m["tool_calls"]:
                    message["tool_calls"] = [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {"name": c["name"], "arguments": json.dumps(c["args"])},
                        }
                        for c in m["tool_calls"]
                    ]
            native.append(message)
        else:
            native += [
                {
                    "role": "tool",
                    "tool_call_id": r["id"],
                    "name": r["name"],
                    "content": r["content"],
                }
                for r in m["results"]
            ]

    body = {
        "model": model,
        "messages": native,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": _schema(t.parameters),
                },
            }
            for t in tools
        ],
        "tool_choice": "auto",
    }
    key = os.environ.get("GROQ_API_KEY", "")
    data = _post(GROQ_URL, body, {"Authorization": f"Bearer {key}"}, client)

    choice = data["choices"][0]
    message = choice["message"]
    calls = []
    for call in message.get("tool_calls") or []:
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            args = {"_unparsed_arguments": call["function"]["arguments"]}
        calls.append({"id": call["id"], "name": call["function"]["name"], "args": args})
    # Send back only the fields the chat format defines (gpt-oss also returns `reasoning`).
    kept = {k: v for k, v in message.items() if k in ("role", "content", "tool_calls")}
    usage = data.get("usage") or {}
    tokens_in, tokens_out = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    return Reply(
        text=message.get("content") or "",
        tool_calls=calls,
        raw={"provider": "groq", "data": kept},
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        stop=choice.get("finish_reason") or "",
        dollars=price("groq", model, tokens_in, tokens_out),
    )
