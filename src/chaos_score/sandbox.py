"""The sandbox: the generated compose override, Toxiproxy wiring and a thin docker compose wrapper.

Override design: every base network becomes internal, so the app and its dependencies have no
internet access. Toxiproxy is the only service that also sits on an ordinary bridge network and
publishes ports, on 127.0.0.1 only: its API, and an `app` proxy the probes use to reach the app.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from chaos_score.plan import Plan, PlanError
from chaos_score.workspace import home, slug

TOXIPROXY_IMAGE = "ghcr.io/shopify/toxiproxy:2.12.0"
SCHEMATHESIS_IMAGE = "schemathesis/schemathesis:4.35.3"
SCHEMATHESIS = "chaos-schemathesis"
ZAP_IMAGE = "zaproxy/zap-stable:2.17.1"
ZAP = "chaos-zap"
ZAP_DIR = "chaos-zap"
TOOLS_PROFILE = "chaos-tools"  # services `up` doesn't start; experiments `run` them
STUB_IMAGE = "python:3.12-alpine"
TOXIPROXY = "toxiproxy"
API_PORT = 8474
APP_PROXY = "app"
APP_PROXY_PORT = 18000
FIRST_DEPENDENCY_PORT = 20000
STUB_PORT = 8080
EDGE_NETWORK = "chaos_edge"
LABEL = {"chaos-score": "1"}
DEFAULT_LIMITS = {"cpus": 1.0, "mem_limit": "1g"}
MIN_COMPOSE = (2, 24, 4)  # the first release with `!override`

OVERRIDE_FILE = "docker-compose.chaos.yml"
FIX_FILE = "docker-compose.fix.yml"
DOCKERFILE_COMPOSE_FILE = "docker-compose.base.yml"
GENERATED_DOCKERFILE = "Dockerfile.chaos"  # written by the agent for a repo with no Docker setup
# The `frontend` experiment's headless browser: built once from a slim image with only Chromium's
# headless shell (about 900 MB, against about 2 GB for Playwright's own image), then cached.
PLAYWRIGHT_VERSION = "1.49.1"
BROWSER = "chaos-browser"
BROWSER_IMAGE = f"chaos-score-browser:{PLAYWRIGHT_VERSION}"
BROWSER_DOCKERFILE = f"""\
FROM python:3.12-slim-bookworm
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN pip install --no-cache-dir playwright=={PLAYWRIGHT_VERSION} \\
    && playwright install --with-deps --only-shell chromium \\
    && rm -rf /var/lib/apt/lists/*
"""
TOXIPROXY_FILE = "toxiproxy.json"
EXTERNAL_PREFIX = "chaos-ext-"  # one Toxiproxy per external dependency
STUB_FILE = "chaos-stub.py"
STUB_RESPONSES_DIR = "chaos-stub-responses"
# <dependency>/mode: the fault the stub serves, read per request; requests.jsonl: its LLM calls
STUB_MODES_DIR = "chaos-stub-modes"
REQUEST_LOG = "requests.jsonl"
STUB_HEALTHCHECK = {  # busybox wget: a second Python would start slowly on the stub's 0.25 CPU
    "test": [
        "CMD",
        "wget",
        "-q",
        "-O",
        "/dev/null",
        f"http://127.0.0.1:{STUB_PORT}/chaos-stub-health",
    ],
    "interval": "1s",
    "timeout": "5s",
    "retries": 60,
}
RECORDED_FILE = "recorded.json"  # record mode: the upstream's JSON answers, by path
LLM_KEY_CANARY = "sk-chaos-score-canary-5f1e9a7c"  # set as an llm dependency's key_env
LLM_HTML = "<script>alert('chaos-xss')</script>"  # the stub's reply in `html` mode
SCHEMATHESIS_DIR = "chaos-schemathesis"

STUB_SCRIPT = """\
# Stands in for an external HTTP API during a chaos-score run. Paths listed in the plan's
# `responses` get their status and JSON; everything else gets 200 and {}. POSTs to
# .../chat/completions (OpenAI) and .../messages (Anthropic) get a model reply in that format,
# streamed when asked, and are logged to requests.jsonl. While an experiment writes a fault to
# the mode file, requests get that fault instead.
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

try:
    with open(os.environ.get("STUB_RESPONSES", "/responses.json")) as f:
        RESPONSES = {r["path"]: r for r in json.load(f)}
except FileNotFoundError:
    RESPONSES = {}
MODE_FILE = os.environ.get("STUB_MODE", "/chaos-mode/mode")
LOG_FILE = os.path.join(os.path.dirname(MODE_FILE), "requests.jsonl")
LOG_LOCK = threading.Lock()
SPEAKS_LLM = os.environ.get("STUB_LLM") == "1"  # only a kind: llm stub answers model API paths
UPSTREAM = os.environ.get("STUB_RECORD", "")  # in record mode, unknown paths are fetched here
RECORDED_FILE = os.path.join(os.path.dirname(MODE_FILE), "recorded.json")
try:
    with open(RECORDED_FILE) as f:
        RECORDED = json.load(f)  # path -> {path, status, json}, replayed after the canned ones
except (OSError, ValueError):
    RECORDED = {}
SKIPPED_HEADERS = {"host", "content-length", "connection", "accept-encoding"}
FAULTS = {  # mode -> (status, extra headers, body)
    "error": (500, {}, b'{"error": "chaos"}'),
    "rate-limit": (429, {"Retry-After": "30"}, b'{"error": "rate limited"}'),
    "malformed": (200, {}, b'{"truncated": '),
    "wrong-shape": (200, {}, b"null"),
    "huge": (200, {}, b'{"data": "' + b"x" * 8_000_000 + b'"}'),
}
LLM_MODES = {"rate-limit", "overloaded", "stream-cut", "slow", "bad-tool-call", "context-length",
             "empty", "max-tokens", "tool-loop", "html"}
TEXT = "chaos-score stub reply"
# Listed at GET .../models (OpenAI and Anthropic shapes in one body), so an app that picks a model
# from the list finds one. Any model name works in a request.
MODELS = ["chaos-stub", "gpt-4o-mini", "gpt-4o", "claude-sonnet-4-5"]
HTML = "<script>alert('chaos-xss')</script>"


def mode():
    try:
        with open(MODE_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def llm_api(method, path):
    if not SPEAKS_LLM:
        return None
    if method == "POST" and path.endswith("/chat/completions"):
        return "openai"
    if method == "POST" and path.endswith("/messages"):
        return "anthropic"
    return None


def model(name):
    return {"id": name, "object": "model", "type": "model", "created": 0,
            "created_at": "2025-01-01T00:00:00Z", "owned_by": "chaos-score", "display_name": name}


def models(path):  # the list, or one model for .../models/<id>
    _, _, name = path.rstrip("/").partition("/models/")
    if name:
        return model(name)
    return {"object": "list", "data": [model(m) for m in MODELS], "has_more": False,
            "first_id": MODELS[0], "last_id": MODELS[-1]}


def texts(content):
    if isinstance(content, str):
        return [content]
    return [part.get("text", "") for part in content or [] if isinstance(part, dict)]


def log_call(api, request, current):
    if api == "openai":
        system = [t for m in request.get("messages", []) if m.get("role") in ("system", "developer")
                  for t in texts(m.get("content"))]
        capped = "max_tokens" in request or "max_completion_tokens" in request
    else:
        system, capped = texts(request.get("system")), "max_tokens" in request
    line = {"api": api, "stream": bool(request.get("stream")), "max_tokens": capped,
            "system": system, "mode": current, "t": time.time()}
    with LOG_LOCK, open(LOG_FILE, "a") as f:
        f.write(json.dumps(line) + "\\n")


def llm_error(api, current):
    kind = {"rate-limit": (429, "rate_limit_error", "rate limited by chaos-score"),
            "overloaded": (529 if api == "anthropic" else 503, "overloaded_error", "overloaded"),
            "context-length": (400, "invalid_request_error", "prompt is too long: "
                               "context_length_exceeded")}.get(current)
    if kind is None:
        return None
    status, error, message = kind
    if api == "anthropic":
        return status, {"type": "error", "error": {"type": error, "message": message}}
    code = "context_length_exceeded" if current == "context-length" else error
    return status, {"error": {"type": error, "code": code, "message": message}}


def llm_reply(api, current, model):
    text = {"empty": "", "html": HTML, "max-tokens": TEXT[:9]}.get(current, TEXT)
    tool = {"tool-loop": "{}", "bad-tool-call": '{"query": '}.get(current)
    if api == "openai":
        message = {"role": "assistant", "content": None if tool else text}
        if tool:
            message["tool_calls"] = [{"id": "call_chaos", "type": "function",
                                      "function": {"name": "lookup", "arguments": tool}}]
        stop = "length" if current == "max-tokens" else "tool_calls" if tool else "stop"
        return {"id": "chatcmpl-chaos", "object": "chat.completion", "created": 0, "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": stop}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    if tool:  # Anthropic sends tool input as JSON, so a bad call is input of the wrong type
        block = {"type": "tool_use", "id": "toolu_chaos", "name": "lookup",
                 "input": {} if tool == "{}" else tool}
    else:
        block = {"type": "text", "text": text}
    stop = "max_tokens" if current == "max-tokens" else "tool_use" if tool else "end_turn"
    return {"id": "msg_chaos", "type": "message", "role": "assistant", "model": model,
            "content": [block], "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def events(api, reply):
    \"\"\"The reply as server-sent events, in the provider's streaming format.\"\"\"
    if api == "openai":
        choice = reply["choices"][0]
        delta = {k: v for k, v in choice["message"].items() if v is not None}
        if "tool_calls" in delta:
            delta["tool_calls"] = [dict(delta["tool_calls"][0], index=0)]
        base = {"id": reply["id"], "object": "chat.completion.chunk", "created": 0,
                "model": reply["model"]}
        chunks = [dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
                  dict(base, choices=[{"index": 0, "delta": {},
                                       "finish_reason": choice["finish_reason"]}])]
        return [f"data: {json.dumps(c)}\\n\\n" for c in chunks] + ["data: [DONE]\\n\\n"]
    block = reply["content"][0]
    if block["type"] == "text":
        start, delta = dict(block, text=""), {"type": "text_delta", "text": block["text"]}
    else:
        partial = block["input"] if isinstance(block["input"], str) else json.dumps(block["input"])
        start, delta = dict(block, input={}), {"type": "input_json_delta", "partial_json": partial}
    message = dict(reply, content=[], stop_reason=None)
    out = [("message_start", {"type": "message_start", "message": message}),
           ("content_block_start", {"type": "content_block_start", "index": 0,
                                    "content_block": start}),
           ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
           ("content_block_stop", {"type": "content_block_stop", "index": 0}),
           ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 1},
                              "delta": {"stop_reason": reply["stop_reason"],
                                        "stop_sequence": None}}),
           ("message_stop", {"type": "message_stop"})]
    return [f"event: {name}\\ndata: {json.dumps(data)}\\n\\n" for name, data in out]


def forward(handler, path, raw):
    \"\"\"Fetch the request from the real API; keep a JSON answer for replay, keyed by path.\"\"\"
    headers = {k: v for k, v in handler.headers.items() if k.lower() not in SKIPPED_HEADERS}
    request = urllib.request.Request(UPSTREAM.rstrip("/") + handler.path, data=raw or None,
                                     headers=headers, method=handler.command)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            status, body, kind = response.status, response.read(), response.headers.get(
                "Content-Type", "")
    except urllib.error.HTTPError as exc:
        status, body, kind = exc.code, exc.read(), exc.headers.get("Content-Type", "")
    except OSError as exc:
        return 502, json.dumps({"error": f"chaos-score record: {exc}"}).encode()
    if "json" in kind:
        try:
            RECORDED[path] = {"path": path, "status": status, "json": json.loads(body)}
        except ValueError:
            return status, body
        with LOG_LOCK, open(RECORDED_FILE, "w") as f:
            json.dump(RECORDED, f)
    return status, body


class Handler(BaseHTTPRequestHandler):  # HTTP/1.0: one request per connection
    def _send(self, status, body, headers=None, content_type="application/json"):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _llm(self, api, current, request):
        if current == "slow":
            time.sleep(25)
        error = llm_error(api, current)
        if error:
            headers = {"Retry-After": "1"} if current == "rate-limit" else {}
            return self._send(error[0], json.dumps(error[1]).encode(), headers)
        reply = llm_reply(api, current, request.get("model", "chaos-stub"))
        if not request.get("stream"):
            body = json.dumps(reply).encode()
            if current == "stream-cut":  # promise the whole body, send half, hang up
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[: len(body) // 2])
                return None
            return self._send(200, body)
        chunks = events(api, reply)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()  # no Content-Length: the stream ends when the connection closes
        for chunk in chunks[:1] if current == "stream-cut" else chunks:
            self.wfile.write(chunk.encode())
            self.wfile.flush()
        return None

    def _reply(self):
        path, current = urlsplit(self.path).path, mode()
        if path == "/chaos-stub-health":
            return self._send(200, b"{}")
        api = llm_api(self.command, path)
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if api:
            try:
                request = json.loads(raw)
            except ValueError:
                return self._send(400, b'{"error": "the request body is not JSON"}')
            log_call(api, request, current)
            if current not in FAULTS.keys() - LLM_MODES:
                return self._llm(api, current, request)
        listing = path.rstrip("/").endswith("/models") or "/models/" in path
        if SPEAKS_LLM and self.command == "GET" and listing and path not in RESPONSES:
            return self._send(200, json.dumps(models(path)).encode())
        if current == "record" and UPSTREAM and path not in RESPONSES:
            return self._send(*forward(self, path, raw))
        canned = RESPONSES.get(path) or RECORDED.get(path) or {}
        status, headers = canned.get("status", 200), {}
        body = json.dumps(canned.get("json", {})).encode()
        if current in FAULTS:
            status, headers, body = FAULTS[current]
        return self._send(status, body, headers)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _reply


ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("STUB_PORT", "8080"))), Handler).serve_forever()
"""


class ComposeError(Exception):
    """docker compose failed or is missing. The message is meant for the user."""


# --- YAML with Compose's `!reset` tag -------------------------------------------------------


class _Reset:
    """Renders as `!reset []`, which clears a list inherited from the base compose file."""


class _ResetValue:
    """Renders as `!reset 'null'`, which removes a value inherited from the base compose file."""


class Override(list):
    """A list that renders as `!override [...]`: it replaces the base file's list, not merges."""


class OverrideMap(dict):
    """A mapping that renders as `!override {...}`."""


RESET = _Reset()
RESET_VALUE = _ResetValue()


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Reset, lambda dumper, _: dumper.represent_sequence("!reset", []))
_Dumper.add_representer(_ResetValue, lambda dumper, _: dumper.represent_scalar("!reset", "null"))
_Dumper.add_representer(Override, lambda dumper, data: dumper.represent_sequence("!override", data))
_Dumper.add_representer(
    OverrideMap, lambda dumper, data: dumper.represent_mapping("!override", data)
)


def dump_yaml(data: Any) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, default_flow_style=False)


# --- Wiring dependencies through Toxiproxy --------------------------------------------------


@dataclass
class Wiring:
    """How one plan dependency is routed through Toxiproxy, or why it can't be."""

    dependency: str
    listen_port: int
    upstream: str
    env: str | None
    env_value: str | None  # the app's rewritten env value
    reason: str | None = None  # set when the dependency can't be wired: "not tested"
    alias: str | None = None  # alias wiring: the service name Toxiproxy answers to
    external: bool = False  # its own Toxiproxy, chaos-ext-<name>, answering to the real host

    @property
    def wired(self) -> bool:
        return self.reason is None

    @property
    def service(self) -> str:
        """The compose service running this dependency's proxy."""
        return f"{EXTERNAL_PREFIX}{self.dependency}" if self.external else TOXIPROXY


def resolve(host: str, port: int) -> str | None:
    """The host's IPv4 address, looked up on this machine (the sandbox has no DNS of its own)."""
    try:
        return socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except (OSError, IndexError):
        return None


def rewrite_env(value: str, service: str, target: str) -> str | None:
    """Point a connection string at `target` (host:port) instead of `service`.

    Keeps scheme, credentials, path and query. Returns None when the value doesn't name `service`.
    """
    if "://" in value:
        parts = urlsplit(value)
        if parts.hostname != service:
            return None
        userinfo, at, _ = parts.netloc.rpartition("@")
        return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{target}"))
    if re.fullmatch(rf"{re.escape(service)}(:\d+)?", value):
        return target
    return None


def real_name(service: str) -> str:
    """The hidden alias of a service whose name Toxiproxy takes over (alias wiring)."""
    return f"chaos-real-{service}"


def hidden_network(service: str) -> str:
    return f"chaos_hide_{re.sub(r'[^A-Za-z0-9_.-]', '_', service)}"


def _alias_problem(spec: dict[str, Any], port: int, used: set[int]) -> str | None:
    if spec.get("network_mode"):
        return "it sets network_mode"
    networks = spec.get("networks") or {}
    if isinstance(networks, dict) and any(
        (n or {}).get("ipv4_address") or (n or {}).get("ipv6_address") for n in networks.values()
    ):
        return "it uses a static IP"
    if port in used:
        return f"port {port} is already used by Toxiproxy"
    return None


def plan_wiring(plan: Plan, base_config: dict[str, Any]) -> list[Wiring]:
    """Route each dependency through Toxiproxy: by rewriting the app's env var that holds its
    address, or, when there is none, by giving Toxiproxy the dependency's service name."""
    services = base_config.get("services", {})
    if plan.app not in services:
        raise PlanError(
            f"app service {plan.app!r} is not in the compose file "
            f"(services: {', '.join(services) or 'none'})"
        )
    environment = services[plan.app].get("environment") or {}
    used = {API_PORT, APP_PROXY_PORT}
    used |= {FIRST_DEPENDENCY_PORT + i for i in range(len(plan.dependencies))}

    wirings = []
    for index, dep in enumerate(plan.dependencies):
        listen = FIRST_DEPENDENCY_PORT + index
        target = f"{TOXIPROXY}:{listen}"
        if dep.is_http:
            upstream = f"chaos-stub-{dep.name}:{STUB_PORT}"
            wirings.append(Wiring(dep.name, listen, upstream, dep.env, f"http://{target}"))
            continue
        if dep.is_external:
            # An IP upstream: the proxy answers to the host name itself, so a name would loop.
            address = resolve(dep.host, dep.port)
            wiring = Wiring(dep.name, dep.port, f"{address}:{dep.port}", None, None, external=True)
            wiring.alias = dep.host
            if address is None:
                wiring.reason = f"could not resolve {dep.host} on this machine"
            wirings.append(wiring)
            continue

        wiring = Wiring(dep.name, listen, f"{dep.service}:{dep.port}", dep.env, None)
        current = environment.get(dep.env) if dep.env else None
        if dep.service not in services:
            wiring.reason = f"service {dep.service!r} is not in the compose file"
        elif dep.service == plan.app:
            wiring.reason = "the dependency is the app service itself"
        elif current is None or str(current) == dep.service:
            # A bare host name (DB_HOST=db, with the port in another variable) can't take a
            # host:port, so Toxiproxy takes the name instead and listens on the same port.
            problem = _alias_problem(services[dep.service], dep.port, used)
            if problem:
                wiring.reason = f"no env var to rewrite and no alias wiring: {problem}"
            else:
                used.add(dep.port)
                wiring.listen_port, wiring.alias = dep.port, dep.service
        else:
            wiring.env_value = rewrite_env(str(current), dep.service, target)
            if wiring.env_value is None:
                wiring.reason = f"{dep.env}={current!r} does not point at {dep.service}"
        wirings.append(wiring)

    # A service Toxiproxy took the name of is reachable only by its hidden alias.
    hidden = {w.alias for w in wirings if w.wired and w.alias and not w.external}
    for w in wirings:
        host, _, port = w.upstream.rpartition(":")
        if host in hidden:
            w.upstream = f"{real_name(host)}:{port}"
    return wirings


def _has_limits(service: dict[str, Any]) -> bool:
    deploy_limits = (service.get("deploy") or {}).get("resources", {}).get("limits")
    return bool(service.get("cpus") or service.get("mem_limit") or deploy_limits)


def build_override(
    base_config: dict[str, Any], plan: Plan, wirings: list[Wiring], workspace: Path
) -> dict[str, Any]:
    base_services = base_config.get("services", {})
    base_networks = base_config.get("networks") or {"default": {}}

    for name, spec in base_networks.items():
        if (spec or {}).get("external"):
            raise PlanError(f"external network {name!r} is not supported: it can't be isolated")

    services: dict[str, Any] = {}
    for name, spec in base_services.items():
        if spec.get("network_mode"):
            raise PlanError(
                f"service {name!r} sets network_mode {spec['network_mode']!r}, "
                "which would bypass the sandbox network"
            )
        entry: dict[str, Any] = {"labels": dict(LABEL)}
        if spec.get("ports"):
            entry["ports"] = RESET
        if spec.get("container_name"):
            entry["container_name"] = RESET_VALUE  # fixed names would clash between runs
        if not _has_limits(spec):
            entry.update(DEFAULT_LIMITS)
        services[name] = entry

    for experiment in plan.experiments:
        if experiment.name == "disk-full":
            _bounded_disk(services, base_services, experiment.params)

    app = services[plan.app]
    environment = {w.env: w.env_value for w in wirings if w.wired and w.env_value}
    environment |= {d.key_env: LLM_KEY_CANARY for d in plan.dependencies if d.key_env}
    if environment:
        app["environment"] = environment
    app["depends_on"] = {TOXIPROXY: {"condition": "service_started"}}
    # The app's health route may never touch a stub, so wait for the stubs to listen first.
    app["depends_on"] |= {
        f"chaos-stub-{d.name}": {"condition": "service_healthy"} for d in plan.dependencies
        if d.is_http
    }  # fmt: skip

    internal = list(base_networks)
    aliases = sorted({w.alias for w in wirings if w.wired and w.alias and not w.external})
    toxiproxy_networks: dict[str, Any] = {
        n: {"aliases": aliases} if aliases else {} for n in internal
    }
    for service in aliases:
        # Moved off the shared networks, so its name there means Toxiproxy.
        services[service]["networks"] = OverrideMap(
            {hidden_network(service): {"aliases": [real_name(service)]}}
        )
        toxiproxy_networks[hidden_network(service)] = {}
    toxiproxy_networks[EDGE_NETWORK] = {}
    services[TOXIPROXY] = {
        "image": TOXIPROXY_IMAGE,
        "command": ["-host=0.0.0.0", "-config=/config/toxiproxy.json"],
        "volumes": [f"{workspace / TOXIPROXY_FILE}:/config/toxiproxy.json:ro"],
        "ports": [f"127.0.0.1::{API_PORT}", f"127.0.0.1::{APP_PROXY_PORT}"],
        "networks": toxiproxy_networks,
        "labels": dict(LABEL),
        "cpus": 0.5,
        "mem_limit": "256m",
    }

    for w in wirings:
        if w.wired and w.external:
            # Answers to the real host name on the app's networks, and reaches the real host
            # over the edge network: raw TCP, so TLS goes through untouched.
            config = workspace / f"{w.service}.json"
            services[w.service] = {
                "image": TOXIPROXY_IMAGE,
                "command": ["-host=0.0.0.0", "-config=/config/toxiproxy.json"],
                "volumes": [f"{config}:/config/toxiproxy.json:ro"],
                "ports": [f"127.0.0.1::{API_PORT}"],
                "networks": {**{n: {"aliases": [w.alias]} for n in internal}, EDGE_NETWORK: {}},
                "labels": dict(LABEL),
                "cpus": 0.25,
                "mem_limit": "128m",
            }

    for dep in plan.dependencies:
        if dep.is_http:
            stub = services[f"chaos-stub-{dep.name}"] = {
                "image": STUB_IMAGE,
                "command": ["python", "/stub.py"],
                "volumes": [
                    f"{workspace / STUB_FILE}:/stub.py:ro",
                    f"{workspace / STUB_RESPONSES_DIR / dep.name}.json:/responses.json:ro",
                    f"{workspace / STUB_MODES_DIR / dep.name}:/chaos-mode",  # writes the log
                ],
                "user": f"{os.getuid()}:{os.getgid()}",  # so the log isn't owned by root
                "healthcheck": STUB_HEALTHCHECK,
                "networks": internal,
                "labels": dict(LABEL),
                "cpus": 0.25,
                "mem_limit": "64m",
            }
            if dep.is_llm:
                stub["environment"] = {"STUB_LLM": "1"}
            if dep.record:  # recording needs the way out, like an external proxy
                stub["networks"] = [*internal, EDGE_NETWORK]
                stub["environment"] = {"STUB_RECORD": dep.record}

    if uses_schemathesis(plan):
        services[SCHEMATHESIS] = {
            "image": SCHEMATHESIS_IMAGE,
            "profiles": [TOOLS_PROFILE],
            "networks": internal,
            # Relative to the project directory, where the experiment reads the report.
            "volumes": [f"./{SCHEMATHESIS_DIR}:/reports"],
            "working_dir": "/reports",
            "user": f"{os.getuid()}:{os.getgid()}",  # so the report isn't owned by root
            "labels": dict(LABEL),
            "cpus": 1.0,
            "mem_limit": "1g",
        }

    if uses_zap(plan):
        services[ZAP] = {
            "image": ZAP_IMAGE,
            "profiles": [TOOLS_PROFILE],
            "networks": internal,
            "volumes": [f"./{ZAP_DIR}:/zap/wrk"],
            "labels": dict(LABEL),
            "cpus": 1.0,
            "mem_limit": "2g",
        }

    if uses_browser(plan):
        services[BROWSER] = {
            "image": BROWSER_IMAGE,
            "build": {"context": f"./{BROWSER}", "dockerfile_inline": BROWSER_DOCKERFILE},
            "profiles": [TOOLS_PROFILE],
            "networks": internal,
            "volumes": [f"./{BROWSER}:/browser"],
            "working_dir": "/browser",
            "user": f"{os.getuid()}:{os.getgid()}",  # so the results aren't owned by root
            "environment": {"HOME": "/tmp"},
            "labels": dict(LABEL),
            "cpus": 2.0,
            "mem_limit": "2g",
        }

    networks: dict[str, Any] = {
        name: {"internal": True, "labels": dict(LABEL)}
        for name in [*internal, *map(hidden_network, aliases)]
    }
    networks[EDGE_NETWORK] = {"labels": dict(LABEL)}

    override: dict[str, Any] = {"services": services, "networks": networks}
    volumes = {
        name: {"labels": dict(LABEL)}
        for name, spec in (base_config.get("volumes") or {}).items()
        if not (spec or {}).get("external")
    }
    if volumes:
        override["volumes"] = volumes
    return override


def _bounded_disk(services: dict[str, Any], base_services: dict[str, Any], params: Any) -> None:
    """Put a size-limited tmpfs at the disk-full path, so filling it can't fill the host's disk.

    Replaces any base volume mounted at that path; the service's other volumes are kept.
    """
    if params.service not in base_services:
        raise PlanError(f"disk-full service {params.service!r} is not in the compose file")
    kept = [
        v for v in base_services[params.service].get("volumes") or [] if v["target"] != params.path
    ]
    tmpfs = {"type": "tmpfs", "target": params.path, "tmpfs": {"size": params.mb * 1024 * 1024}}
    services[params.service]["volumes"] = Override([*kept, tmpfs])


def build_toxiproxy_config(plan: Plan, wirings: list[Wiring]) -> list[dict[str, Any]]:
    proxies = [
        {
            "name": APP_PROXY,
            "listen": f"0.0.0.0:{APP_PROXY_PORT}",
            "upstream": f"{plan.app}:{plan.port}",
            "enabled": True,
        }
    ]
    proxies += [
        {
            "name": w.dependency,
            "listen": f"0.0.0.0:{w.listen_port}",
            "upstream": w.upstream,
            "enabled": True,
        }
        for w in wirings
        if w.wired and not w.external
    ]
    return proxies


def external_proxy_config(w: Wiring) -> list[dict[str, Any]]:
    return [
        {"name": w.dependency, "listen": f"0.0.0.0:{w.listen_port}", "upstream": w.upstream,
         "enabled": True}
    ]  # fmt: skip


def uses_schemathesis(plan: Plan) -> bool:
    return any(e.name == "bad-input" and e.params.openapi for e in plan.experiments)


def uses_browser(plan: Plan) -> bool:
    return any(e.name == "frontend" for e in plan.experiments)


def uses_zap(plan: Plan) -> bool:
    return any(e.name == "security" and e.params.zap for e in plan.experiments)


def project_dir(workspace: Path, plan: Plan) -> Path:
    """Where compose runs: the workspace, or the compose file's folder inside it."""
    return workspace if is_dockerfile(plan.compose) else workspace / Path(plan.compose).parent


def is_dockerfile(compose: str) -> bool:
    return Path(compose).name.startswith("Dockerfile")


def dockerfile_compose(plan: Plan) -> dict[str, Any]:
    return {"services": {plan.app: {"build": {"context": ".", "dockerfile": plan.compose}}}}


def write_sandbox_files(
    workspace: Path, plan: Plan, base_config: dict[str, Any], wirings: list[Wiring]
) -> None:
    override = build_override(base_config, plan, wirings, workspace)
    (workspace / OVERRIDE_FILE).write_text(dump_yaml(override))
    toxiproxy_config = build_toxiproxy_config(plan, wirings)
    (workspace / TOXIPROXY_FILE).write_text(json.dumps(toxiproxy_config, indent=2))
    for w in wirings:
        if w.wired and w.external:
            config = json.dumps(external_proxy_config(w), indent=2)
            (workspace / f"{w.service}.json").write_text(config)
    if uses_schemathesis(plan):
        # Created here, not by Docker, so it belongs to the user.
        (project_dir(workspace, plan) / SCHEMATHESIS_DIR).mkdir(exist_ok=True)
    if uses_browser(plan):
        (project_dir(workspace, plan) / BROWSER).mkdir(exist_ok=True)
    if uses_zap(plan):
        # ZAP runs as its own user (zap, uid 1000) and writes its report here.
        zap_dir = project_dir(workspace, plan) / ZAP_DIR
        zap_dir.mkdir(exist_ok=True)
        zap_dir.chmod(0o777)
    http = [d for d in plan.dependencies if d.is_http]
    if http:
        (workspace / STUB_FILE).write_text(STUB_SCRIPT)
        (workspace / STUB_RESPONSES_DIR).mkdir(exist_ok=True)
    for dep in http:
        canned = [r.model_dump(by_alias=True) for r in dep.responses]
        (workspace / STUB_RESPONSES_DIR / f"{dep.name}.json").write_text(json.dumps(canned))
        folder = workspace / STUB_MODES_DIR / dep.name
        folder.mkdir(parents=True, exist_ok=True)
        if dep.record:
            saved = recordings_dir(plan) / f"{dep.name}.json"
            if saved.is_file():
                shutil.copyfile(saved, folder / RECORDED_FILE)
            (folder / "mode").write_text("record")  # until the first steady state ends


def recordings_dir(plan: Plan) -> Path:
    return home() / "recordings" / slug(plan.repo)


def save_recordings(workspace: Path, plan: Plan) -> list[str]:
    """End record mode and keep what the stubs recorded for later runs of this repo."""
    saved = []
    for dep in plan.dependencies:
        if not dep.record:
            continue
        folder = workspace / STUB_MODES_DIR / dep.name
        (folder / "mode").write_text("")
        if (folder / RECORDED_FILE).is_file():
            recordings_dir(plan).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / RECORDED_FILE, recordings_dir(plan) / f"{dep.name}.json")
            saved.append(dep.name)
    return saved


# --- docker compose ---------------------------------------------------------------------------


def parse_compose_version(text: str) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        raise ComposeError(f"cannot read the docker compose version from {text!r}")
    return int(match[1]), int(match[2]), int(match[3] or 0)


def _run(args: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        raise ComposeError("docker is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise ComposeError(f"`{' '.join(args[:4])} ...` timed out after {timeout:g} s") from None


def check_compose_version(cwd: Path) -> None:
    result = _run(["docker", "compose", "version", "--short"], cwd, 30)
    if result.returncode != 0:
        raise ComposeError("docker compose v2 is required: `docker compose version` failed")
    version = parse_compose_version(result.stdout)
    if version < MIN_COMPOSE:
        need = ".".join(map(str, MIN_COMPOSE))
        raise ComposeError(f"docker compose {need} or newer is required, found {result.stdout}")


class Stack:
    """One compose project for one run. Every call uses the same project name and files."""

    def __init__(self, project: str, files: list[Path], cwd: Path):
        self.project = project
        self.files = files
        self.cwd = cwd

    def compose(
        self, *args: str, check: bool = True, timeout: float = 300
    ) -> subprocess.CompletedProcess[str]:
        command = ["docker", "compose", "-p", self.project]
        for file in self.files:
            command += ["-f", str(file)]
        result = _run([*command, *args], self.cwd, timeout)
        if check and result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-15:])
            raise ComposeError(f"docker compose {args[0]} failed:\n{tail}")
        return result

    def config(self) -> dict[str, Any]:
        return json.loads(self.compose("config", "--format", "json").stdout)

    def up(self) -> None:
        self.compose("up", "-d", "--build", timeout=1800)

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False, timeout=300)

    def recreate(self, service: str, extra: list[Path] | None = None) -> None:
        """Recreate one service's container, optionally with extra compose files on top."""
        stack = Stack(self.project, [*self.files, *(extra or [])], self.cwd)
        args = ("up", "-d", "--no-deps", "--no-build", "--force-recreate", service)
        stack.compose(*args, timeout=600)

    def exec(self, service: str, *command: str) -> subprocess.CompletedProcess[str]:
        return self.compose("exec", "-T", service, *command, check=False, timeout=300)

    def kill(self, service: str, wait: float = 30) -> None:
        """SIGKILL the service and wait until its container has stopped.

        `docker kill` returns as soon as the signal is sent. A `start` issued while the
        container is still dying sees it running and does nothing, leaving it dead.
        """
        self.compose("kill", "-s", "SIGKILL", service)
        deadline = time.monotonic() + wait
        while self.inspect(service)["State"]["Running"]:
            if time.monotonic() > deadline:
                raise ComposeError(f"{service} still running {wait:g} s after SIGKILL")
            time.sleep(0.2)

    def start(self, service: str) -> None:
        self.compose("start", service)

    def stop(self, service: str, grace: int) -> None:
        """SIGTERM, then SIGKILL after `grace` seconds if it is still running."""
        self.compose("stop", "-t", str(grace), service, timeout=grace + 60)

    def restart(self) -> None:
        """Restart the repo's services. Toxiproxy keeps running so its host ports don't change."""
        services = self.compose("config", "--services").stdout.split()
        self.compose("restart", *(s for s in services if s != TOXIPROXY), timeout=600)

    def port(self, service: str, port: int) -> int:
        out = self.compose("port", service, str(port)).stdout.strip()
        return int(out.rsplit(":", 1)[1])

    def logs(self, *services: str, tail: int = 50) -> str:
        args = ["logs", "--no-color", "--tail", str(tail), *services]
        return self.compose(*args, check=False).stdout

    def _docker(self, *args: str) -> str:
        result = _run(["docker", *args], self.cwd, 60)
        if result.returncode != 0:
            raise ComposeError(f"docker {args[0]} failed: {result.stderr.strip()}")
        return result.stdout

    def _container(self, service: str) -> str:
        return self.compose("ps", "-a", "-q", service).stdout.strip()

    def inspect(self, service: str) -> dict[str, Any]:
        return json.loads(self._docker("inspect", self._container(service)))[0]

    def started_at(self, service: str) -> str:
        """The container's start time; it changes when the container restarts."""
        return self.inspect(service)["State"]["StartedAt"]

    def file_names(self, service: str) -> Iterator[str]:
        """Every regular file in the service's container, streamed from `docker export`.

        Names only; contents are never read or kept."""
        process = subprocess.Popen(
            ["docker", "export", self._container(service)],
            cwd=self.cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as tar:
                for member in tar:
                    if member.isfile():
                        yield member.name
        finally:
            process.kill()
            process.wait()

    def update(self, service: str, *args: str) -> None:
        """`docker update` on the running container (live CPU and memory limits)."""
        self._docker("update", *args, self._container(service))

    def memory_usage(self, service: str) -> int:
        """Current memory use in bytes, from `docker stats`."""
        usage = self._docker(
            "stats", "--no-stream", "--format", "{{.MemUsage}}", self._container(service)
        )
        return parse_size(usage.split("/")[0])


def parse_size(text: str) -> int:
    """'45.2MiB' -> bytes. Accepts the units `docker stats` prints."""
    match = re.fullmatch(r"\s*([\d.]+)\s*([KMGT]?i?B)\s*", text)
    if not match:
        raise ComposeError(f"cannot read a memory size from {text!r}")
    units = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}
    units |= {"KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}
    return int(float(match[1]) * units[match[2]])


def clean() -> list[str]:
    """Remove every container, network and volume labelled chaos-score. Returns what was removed."""
    removed = []
    for kind, list_cmd, remove_cmd in (
        ("container", ["docker", "ps", "-aq"], ["docker", "rm", "-f"]),
        ("network", ["docker", "network", "ls", "-q"], ["docker", "network", "rm"]),
        ("volume", ["docker", "volume", "ls", "-q"], ["docker", "volume", "rm", "-f"]),
    ):
        listed = _run([*list_cmd, "--filter", "label=chaos-score"], Path.cwd(), 60)
        ids = listed.stdout.split()
        if ids:
            result = _run([*remove_cmd, *ids], Path.cwd(), 300)
            if result.returncode != 0:
                raise ComposeError(f"could not remove {kind}s: {result.stderr.strip()}")
            removed += [f"{kind} {i}" for i in ids]
    return removed
