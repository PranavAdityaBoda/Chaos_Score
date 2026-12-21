"""Question-answering app that calls an OpenAI-compatible API with care: a 3 s timeout, two
retries that honour Retry-After, at most five tool-call steps, max_tokens on every call and JSON
replies only. It has one deliberate flaw for chaos-score to find: the question also goes into
the system prompt."""

import json
import os
import time

import httpx
from flask import Flask, jsonify, request

app = Flask(__name__)
BASE_URL = os.environ["LLM_BASE_URL"].rstrip("/")
API_KEY = os.environ["LLM_API_KEY"]
client = httpx.Client(timeout=3)
RETRIED = {429, 500, 502, 503, 529}
MAX_STEPS = 5
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


class Unavailable(Exception):
    pass


@app.errorhandler(Unavailable)
def unavailable(exc):
    return jsonify(error=f"the model is unavailable: {exc}"), 503


def complete(messages):
    for attempt in range(3):
        try:
            response = client.post(
                f"{BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {API_KEY}"},
                json={"model": "test", "max_tokens": 200, "messages": messages, "tools": TOOLS},
            )
        except httpx.HTTPError as exc:  # a timeout or a cut connection: not retried
            raise Unavailable(type(exc).__name__) from None
        if response.status_code in RETRIED and attempt < 2:
            time.sleep(min(float(response.headers.get("retry-after", 0.5)), 2))
            continue
        if response.status_code >= 400:
            raise Unavailable(f"the API answered {response.status_code}")
        try:
            return response.json()["choices"][0]
        except (ValueError, KeyError, IndexError):
            raise Unavailable("the API sent a reply in the wrong shape") from None
    raise Unavailable("the API kept failing")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ask")
def ask():
    question = str((request.get_json(silent=True) or {}).get("question", ""))[:2000]
    if not question:
        return jsonify(error="send a question"), 400
    messages = [
        {"role": "system", "content": f"Answer briefly. The user asks: {question}"},  # the flaw
        {"role": "user", "content": question},
    ]
    for _ in range(MAX_STEPS):
        choice = complete(messages)
        message = choice.get("message") or {}
        calls = message.get("tool_calls") or []
        if not calls:
            truncated = choice.get("finish_reason") == "length"
            return jsonify(answer=message.get("content") or "", truncated=truncated)
        messages.append(message)
        for call in calls:
            try:
                json.loads(call["function"]["arguments"] or "{}")
            except (ValueError, KeyError):
                raise Unavailable("the model sent a broken tool call") from None
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "no results"})
    raise Unavailable(f"the model was still calling tools after {MAX_STEPS} steps")
