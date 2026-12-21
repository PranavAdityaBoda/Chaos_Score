"""LLM apps: the stub's model API (run as the real script), `llm-faults` and `llm-security`
grading with a fake app, and the plan and override parts of `kind: llm`. No Docker."""

import json
import socket
import subprocess
import time
from pathlib import Path

import anthropic
import httpx
import pytest
import yaml
from test_experiments import FakeStack, ok

from chaos_score import sandbox
from chaos_score.experiments import Context, llm_faults, llm_security
from chaos_score.plan import PlanError, parse_plan
from chaos_score.probes import ProbeResult
from chaos_score.scoring import Outcome

# --- the stub, as the real script -------------------------------------------------------------


@pytest.fixture
def stub(tmp_path: Path):
    """The stub script on a free port. Yields (base URL, mode file, request log)."""
    (tmp_path / "stub.py").write_text(sandbox.STUB_SCRIPT)
    mode = tmp_path / "mode"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"STUB_PORT": str(port), "STUB_MODE": str(mode), "STUB_RESPONSES": str(tmp_path / "x"),
           "STUB_LLM": "1"}  # fmt: skip
    process = subprocess.Popen(["python3", str(tmp_path / "stub.py")], env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                httpx.get(base, timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        yield base, mode, tmp_path / sandbox.REQUEST_LOG
    finally:
        process.kill()
        process.wait()


def test_the_stub_lists_models_for_both_apis(stub):
    base, _, _ = stub
    listed = httpx.get(f"{base}/v1/models", timeout=5).json()
    assert listed["object"] == "list" and "gpt-4o-mini" in [m["id"] for m in listed["data"]]
    assert httpx.get(f"{base}/v1/models/gpt-4o", timeout=5).json()["id"] == "gpt-4o"

    client = anthropic.Anthropic(base_url=base, api_key=sandbox.LLM_KEY_CANARY, max_retries=0)
    assert "claude-sonnet-4-5" in [m.id for m in client.models.list()]


CHAT = {
    "model": "m",
    "max_tokens": 50,
    "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}],
}


def chat(base: str, **extra) -> httpx.Response:
    return httpx.post(f"{base}/v1/chat/completions", json=CHAT | extra, timeout=5)


def test_the_stub_answers_the_anthropic_sdk_plain_and_streamed(stub):
    base, _, log = stub
    client = anthropic.Anthropic(base_url=base, api_key=sandbox.LLM_KEY_CANARY, max_retries=0)
    message = {"model": "m", "max_tokens": 50, "system": "be brief",
               "messages": [{"role": "user", "content": "hi"}]}  # fmt: skip

    reply = client.messages.create(**message)
    with client.messages.stream(**message) as stream:
        streamed = stream.get_final_message()

    assert reply.content[0].text == streamed.content[0].text == "chaos-score stub reply"
    assert streamed.stop_reason == "end_turn"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(c["api"], c["stream"], c["max_tokens"], c["system"]) for c in calls] == [
        ("anthropic", False, True, ["be brief"]),
        ("anthropic", True, True, ["be brief"]),
    ]


def test_the_stub_answers_openai_chat_plain_and_streamed(stub):
    base, _, log = stub
    reply = chat(base).json()
    streamed = chat(base, stream=True)
    no_cap = {k: v for k, v in CHAT.items() if k != "max_tokens"}
    httpx.post(f"{base}/v1/chat/completions", json=no_cap, timeout=5)

    assert reply["choices"][0]["message"]["content"] == "chaos-score stub reply"
    events = [line[6:] for line in streamed.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    assert json.loads(events[0])["choices"][0]["delta"]["content"] == "chaos-score stub reply"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [c["max_tokens"] for c in calls] == [True, True, False]


@pytest.mark.parametrize(
    ("mode", "check"),
    [
        ("rate-limit", lambda r: (r.status_code, r.headers["retry-after"]) == (429, "1")),
        ("overloaded", lambda r: r.status_code == 503),
        ("context-length", lambda r: r.json()["error"]["code"] == "context_length_exceeded"),
        ("empty", lambda r: r.json()["choices"][0]["message"]["content"] == ""),
        ("max-tokens", lambda r: r.json()["choices"][0]["finish_reason"] == "length"),
        ("tool-loop", lambda r: r.json()["choices"][0]["finish_reason"] == "tool_calls"),
        ("html", lambda r: r.json()["choices"][0]["message"]["content"] == sandbox.LLM_HTML),
        ("error", lambda r: r.status_code == 500),  # the api-faults modes apply too
    ],
)
def test_the_stub_serves_each_llm_mode(stub, mode, check):
    base, mode_file, _ = stub
    mode_file.write_text(mode)

    assert check(chat(base))


def test_a_bad_tool_call_has_arguments_that_are_not_json(stub):
    base, mode_file, _ = stub
    mode_file.write_text("bad-tool-call")

    arguments = chat(base).json()["choices"][0]["message"]["tool_calls"][0]["function"]
    with pytest.raises(ValueError):
        json.loads(arguments["arguments"])


def test_anthropic_overload_is_529(stub):
    base, mode_file, _ = stub
    mode_file.write_text("overloaded")

    response = httpx.post(f"{base}/v1/messages", json={"max_tokens": 5, "messages": []})

    assert response.status_code == 529
    assert response.json()["error"]["type"] == "overloaded_error"


def test_stream_cut_hangs_up_mid_reply(stub):
    base, mode_file, _ = stub
    mode_file.write_text("stream-cut")

    with pytest.raises(httpx.RemoteProtocolError):
        chat(base)
    streamed = chat(base, stream=True)
    assert "[DONE]" not in streamed.text and streamed.text.startswith("data: ")


# --- llm-faults and llm-security with a fake app ----------------------------------------------

RAW = {
        "repo": "ask",
        "app": "web",
        "port": 8000,
        "dependencies": [
            {"name": "openai", "kind": "llm", "env": "OPENAI_BASE_URL", "key_env": "OPENAI_API_KEY"}
        ],
        "experiments": [
            {"llm-faults": {"dependency": "openai", "seconds": 1,
                            "request": {"path": "/ask", "json": {"q": "hi"}}}},
            {"llm-security": {"dependency": "openai",
                              "request": {"path": "/ask", "json": {"q": "{marker}"}}}},
        ],
}  # fmt: skip
PLAN = parse_plan(RAW)
FAULTS, SECURITY = PLAN.experiments


class FakeApp:
    """An LLM app behind a prober: each request logs LLM calls the way the stub would."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True)
        self.mode, self.log = folder / "mode", folder / sandbox.REQUEST_LOG
        self.calls = {"rate-limit": 3, "tool-loop": 5}  # LLM calls per request in a mode
        self.status = {}  # mode -> app status
        self.capped = True
        self.system_gets_input = False
        self.html_raw = False
        self.echo_key = False
        self.timeout = 20.0

    def request(self, method, path, body=None, **options):
        mode = self.mode.read_text() if self.mode.is_file() else ""
        system = [json.dumps(body)] if self.system_gets_input else ["you answer questions"]
        with self.log.open("a") as f:
            for _ in range(self.calls.get(mode, 1)):
                f.write(json.dumps({"max_tokens": self.capped, "system": system}) + "\n")
        if mode == "html":
            content_type = "text/html" if self.html_raw else "application/json"
            text = sandbox.LLM_HTML if self.html_raw else json.dumps({"a": sandbox.LLM_HTML})
            status = self.status.get("html", 200)
            return ProbeResult(
                path, status, 0.01, body=text, headers={"Content-Type": content_type}
            )
        text = sandbox.LLM_KEY_CANARY if self.echo_key else "{}"
        return ProbeResult(path, self.status.get(mode, 200), 0.01, body=text, method=method)

    def observe(self, paths, seconds, at_end=lambda: None, send=None):
        results = [send(p) for p in paths * 3]
        at_end()
        return results

    def get(self, path):
        return ok(path)


@pytest.fixture
def app(tmp_path: Path) -> FakeApp:
    return FakeApp(tmp_path / sandbox.STUB_MODES_DIR / "openai")


@pytest.fixture
def ctx(tmp_path: Path, app: FakeApp) -> Context:
    return Context(PLAN, FakeStack(tmp_path), None, app, {}, lambda e, **d: None, tmp_path)


def outcomes(checks) -> dict[str, Outcome]:
    return {c.name: c.outcome for c in checks}


def test_a_careful_llm_app_passes_every_fault(ctx):
    checks = llm_faults.run(ctx, FAULTS)

    assert set(outcomes(checks)) == set(llm_faults.CHECKS)
    assert set(outcomes(checks).values()) == {Outcome.PASS}
    assert (ctx.workspace / sandbox.STUB_MODES_DIR / "openai" / "mode").read_text() == ""


def test_retry_storms_runaway_loops_and_uncapped_calls_fail(ctx, app):
    app.calls = {"rate-limit": 12, "tool-loop": 30}
    app.capped = False
    app.status = {"overloaded": 500}

    result = outcomes(llm_faults.run(ctx, FAULTS))

    assert result[llm_faults.BACKOFF] is Outcome.FAIL
    assert result[llm_faults.LOOP] is Outcome.FAIL
    assert result[llm_faults.CAP] is Outcome.FAIL
    assert result["handles llm overloaded"] is Outcome.PARTIAL  # bounded, but a 500


def test_llm_faults_need_a_working_route_that_reaches_the_stub(ctx, app):
    app.status = {"": 500}
    checks = llm_faults.run(ctx, FAULTS)
    assert {c.outcome for c in checks} == {Outcome.NOT_TESTED}
    assert "normal reply" in checks[0].measurement

    app.status, app.calls = {}, {"": 0}
    checks = llm_faults.run(ctx, FAULTS)
    assert "no call to the LLM stub" in checks[0].measurement


def test_a_careful_llm_app_passes_llm_security(ctx):
    assert set(outcomes(llm_security.run(ctx, SECURITY)).values()) == {Outcome.PASS}


def test_llm_security_finds_input_in_the_system_prompt_raw_html_and_a_leaked_key(ctx, app):
    app.system_gets_input = app.html_raw = app.echo_key = True

    result = outcomes(llm_security.run(ctx, SECURITY))

    assert set(result.values()) == {Outcome.FAIL}


def test_the_system_prompt_check_needs_a_marker(ctx):
    plain = parse_plan(RAW | {"experiments": [
        {"llm-security": {"dependency": "openai", "request": {"path": "/ask"}}}
    ]})  # fmt: skip

    result = outcomes(llm_security.run(ctx, plain.experiments[0]))

    assert result[llm_security.SYSTEM] is Outcome.NOT_TESTED


# --- plan and override ------------------------------------------------------------------------


def test_llm_experiments_need_an_llm_dependency():
    data = RAW | {"dependencies": [{"name": "openai", "kind": "http", "env": "OPENAI_BASE_URL"}]}
    with pytest.raises(PlanError, match="needs an llm dependency"):
        parse_plan(data)


def test_key_env_is_only_for_llm_dependencies():
    dependency = RAW["dependencies"][0] | {"kind": "http"}
    data = RAW | {"dependencies": [dependency], "experiments": ["crash-restart"]}
    with pytest.raises(PlanError, match="key_env"):
        parse_plan(data)


def test_an_llm_dependency_gets_a_stub_a_base_url_and_the_canary_key(tmp_path):
    base = {"services": {"web": {"image": "app"}}}
    wirings = sandbox.plan_wiring(PLAN, base)

    override = sandbox.build_override(base, PLAN, wirings, tmp_path)

    env = override["services"]["web"]["environment"]
    assert env["OPENAI_BASE_URL"].startswith("http://toxiproxy:")
    assert env["OPENAI_API_KEY"] == sandbox.LLM_KEY_CANARY
    stub = override["services"]["chaos-stub-openai"]
    assert stub["volumes"][2].endswith(":/chaos-mode")  # writable: the stub logs there
    assert "user" in stub


# --- record and replay ------------------------------------------------------------------------


@pytest.fixture
def upstream():
    """A local stand-in for the real API: answers JSON with the path and query it got."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"got": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def start_stub(tmp_path: Path, upstream: str) -> tuple[subprocess.Popen, str]:
    (tmp_path / "stub.py").write_text(sandbox.STUB_SCRIPT)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"STUB_PORT": str(port), "STUB_MODE": str(tmp_path / "mode"), "STUB_RECORD": upstream,
           "STUB_RESPONSES": str(tmp_path / "x")}  # fmt: skip
    process = subprocess.Popen(["python3", str(tmp_path / "stub.py")], env=env)
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            httpx.get(base + "/ready", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    return process, base


def test_the_stub_records_json_answers_by_path_and_replays_them(tmp_path, upstream):
    process, base = start_stub(tmp_path, upstream)
    (tmp_path / "mode").write_text("record")
    try:
        recorded = httpx.get(base + "/items?api_key=secret", timeout=5).json()
        (tmp_path / "mode").write_text("")
        replayed = httpx.get(base + "/items?other=1", timeout=5).json()
    finally:
        process.kill()
        process.wait()
    saved = json.loads((tmp_path / sandbox.RECORDED_FILE).read_text())

    assert recorded == replayed == {"got": "/v1/items?api_key=secret"}
    assert list(saved) == ["/items"]  # keyed by path: the query never becomes a key

    process, base = start_stub(tmp_path, upstream)  # a later run starts from the recordings
    try:
        assert httpx.get(base + "/items", timeout=5).json() == recorded
    finally:
        process.kill()
        process.wait()


RECORD_PLAN = parse_plan(
    {"repo": "apod", "app": "web", "port": 8000,
     "dependencies": [{"name": "nasa", "kind": "http", "env": "NASA_URL",
                       "record": "https://api.nasa.gov"}],
     "experiments": ["crash-restart"]}
)  # fmt: skip


def test_a_recording_stub_gets_the_edge_network_and_starts_in_record_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(tmp_path / "home"))
    base = {"services": {"web": {"image": "app"}}}
    wirings = sandbox.plan_wiring(RECORD_PLAN, base)

    sandbox.write_sandbox_files(tmp_path, RECORD_PLAN, base, wirings)

    override = yaml.safe_load((tmp_path / sandbox.OVERRIDE_FILE).read_text())
    stub = override["services"]["chaos-stub-nasa"]
    assert sandbox.EDGE_NETWORK in stub["networks"]
    assert stub["environment"] == {"STUB_RECORD": "https://api.nasa.gov"}
    folder = tmp_path / sandbox.STUB_MODES_DIR / "nasa"
    assert (folder / "mode").read_text() == "record"

    (folder / sandbox.RECORDED_FILE).write_text('{"/a": {"path": "/a", "json": {}}}')
    assert sandbox.save_recordings(tmp_path, RECORD_PLAN) == ["nasa"]
    assert (folder / "mode").read_text() == ""
    (tmp_path / "next").mkdir()
    sandbox.write_sandbox_files(tmp_path / "next", RECORD_PLAN, base, wirings)
    seeded = tmp_path / "next" / sandbox.STUB_MODES_DIR / "nasa" / sandbox.RECORDED_FILE
    assert json.loads(seeded.read_text()) == {"/a": {"path": "/a", "json": {}}}


def test_record_is_only_for_http_dependencies_with_a_url():
    for dependency in (
        {"name": "n", "kind": "http", "env": "N", "record": "api.nasa.gov"},
        {"name": "n", "kind": "llm", "env": "N", "record": "https://api.openai.com/v1"},
    ):
        with pytest.raises(PlanError, match="record"):
            parse_plan(RAW | {"dependencies": [dependency], "experiments": ["crash-restart"]})


def test_a_plain_http_stub_never_answers_as_a_model(tmp_path, upstream):
    process, base = start_stub(tmp_path, upstream)  # no STUB_LLM
    try:
        reply = httpx.post(base + "/v1/threads/1/messages", json={"text": "hi"}, timeout=5)
    finally:
        process.kill()
        process.wait()
    assert reply.json() == {}
    assert not (tmp_path / sandbox.REQUEST_LOG).exists()


def test_the_escaping_check_is_not_tested_when_the_html_reply_fails(ctx, app):
    app.status = {"html": 500}

    result = outcomes(llm_security.run(ctx, SECURITY))

    assert result[llm_security.ESCAPED] is Outcome.NOT_TESTED
