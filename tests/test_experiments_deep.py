"""Decision logic of the milestone 7 experiments: deeper chaos and the security probes."""

import subprocess
import time
from pathlib import Path

import pytest
from test_experiments import FakeProber, FakeStack, FakeToxiproxy

from chaos_score.experiments import (
    Context,
    api_faults,
    db_readonly,
    dep_cut,
    dep_restart,
    dep_throttle,
    deps_down,
    graceful,
    graceful_shutdown,
    security,
)
from chaos_score.plan import parse_plan
from chaos_score.probes import ProbeResult
from chaos_score.report import build_result, summary
from chaos_score.sandbox import Wiring
from chaos_score.scoring import SECURITY, Check, Outcome, points_at_stake, score

PLAN = parse_plan(
    {
        "repo": "notes",
        "app": "web",
        "port": 8000,
        "probes": {
            "read": ["/notes"],
            "write": [{"path": "/notes", "json": {"text": "{marker}"}, "check": "/notes"}],
        },
        "dependencies": [
            {
                "name": "redis",
                "kind": "redis",
                "env": "REDIS_URL",
                "service": "redis",
                "port": 6379,
            },
            {"name": "db", "kind": "postgres", "env": "DB_URL", "service": "db", "port": 5432},
            {"name": "weather", "kind": "http", "env": "WEATHER_URL"},
        ],
        "experiments": [
            {"dep-throttle": {"dependency": "redis", "seconds": 1}},
            {"dep-cut": {"dependency": "redis", "seconds": 1}},
            {"deps-down": {"seconds": 1}},
            {"dep-restart": {"dependency": "redis", "seconds": 0}},
            {"db-readonly": {"dependency": "db", "seconds": 1}},
            {"api-faults": {"dependency": "weather", "modes": ["error", "huge"], "seconds": 1}},
            {"graceful-shutdown": {"users": 4, "grace": 1}},
            {"security": {"protected": ["/admin"], "rate_limited": ["POST /login"]}},
        ],
    }
)
EXPERIMENT = {e.name: e for e in PLAN.experiments}


class Stack(FakeStack):
    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.files: list[str] = []
        self.exit_code = 0

    def kill(self, service):
        self.calls.append(("kill", service))

    def start(self, service):
        self.calls.append(("start", service))

    def stop(self, service, grace):
        self.calls.append(("stop", service, grace))
        time.sleep(0.3)

    def inspect(self, service):
        info = super().inspect(service)
        info["State"]["ExitCode"] = self.exit_code
        return info

    def file_names(self, service):
        return iter(self.files)

    def exec(self, service, *command):
        self.calls.append(("exec", *command))
        return subprocess.CompletedProcess(command, 0, "ALTER SYSTEM\nOK\n", "")


class Toxiproxy(FakeToxiproxy):
    def add_toxic(self, proxy, name, kind, attributes):
        self.toxics.append((proxy, kind, attributes))


def wiring(name: str) -> Wiring:
    return Wiring(name, 20000, f"{name}:1", None, None)


@pytest.fixture
def ctx(tmp_path: Path) -> Context:
    return Context(
        plan=PLAN,
        stack=Stack(tmp_path),
        toxiproxy=Toxiproxy(),
        prober=FakeProber(),
        wirings={name: wiring(name) for name in ("redis", "db", "weather")},
        trace=lambda event, **details: None,
        workspace=tmp_path,
    )


# --- toxics -----------------------------------------------------------------------------------


def test_dep_throttle_and_dep_cut_use_bandwidth_and_limit_data(ctx):
    throttled = dep_throttle.run(ctx, EXPERIMENT["dep-throttle"])
    cut = dep_cut.run(ctx, EXPERIMENT["dep-cut"])

    assert ctx.toxiproxy.toxics == [
        ("redis", "bandwidth", {"rate": 1}),
        ("redis", "limit_data", {"bytes": 256}),
    ]
    assert [c.outcome for c in throttled + cut] == [Outcome.PASS] * 4


def test_deps_down_blackholes_every_wired_dependency_at_once(ctx):
    ctx.wirings["weather"].reason = "not wired"

    checks = deps_down.run(ctx, EXPERIMENT["deps-down"])

    assert {proxy for proxy, _, _ in ctx.toxiproxy.toxics} == {"redis", "db"}
    assert checks[0].name == "answers with every dependency down"


def test_deps_down_needs_two_wired_dependencies(ctx):
    for name in ("db", "weather"):
        ctx.wirings[name].reason = "not wired"

    checks = deps_down.run(ctx, EXPERIMENT["deps-down"])

    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)


# --- dep-restart ------------------------------------------------------------------------------


def test_dep_restart_kills_and_starts_the_dependency_and_finds_the_writes(ctx):
    reconnect, data = dep_restart.run(ctx, EXPERIMENT["dep-restart"])

    assert ("kill", "redis") in ctx.stack.calls and ("start", "redis") in ctx.stack.calls
    assert (reconnect.outcome, data.outcome) == (Outcome.PASS, Outcome.PASS)


def test_a_redirect_after_a_form_post_counts_as_an_acknowledged_write(ctx):
    ctx.prober.status_for = lambda method, path, options: 302 if method == "POST" else 200

    _, data = dep_restart.run(ctx, EXPERIMENT["dep-restart"])

    assert data.outcome is Outcome.PASS


def test_dep_restart_fails_the_data_check_when_acknowledged_writes_are_lost(ctx):
    original = ctx.stack.start

    def start_and_forget(service):
        original(service)
        ctx.prober.store.clear()  # Redis without AOF: the restart lost the data

    ctx.stack.start = start_and_forget

    _, data = dep_restart.run(ctx, EXPERIMENT["dep-restart"])

    assert data.outcome is Outcome.FAIL
    assert data.measurement == "1 of 1 acknowledged writes lost"


# --- db-readonly ------------------------------------------------------------------------------


def test_db_readonly_passes_when_writes_get_a_clean_503(ctx):
    ctx.prober.status_for = lambda method, path, options: 503 if method == "POST" else 200

    checks = db_readonly.run(ctx, EXPERIMENT["db-readonly"])

    assert [c.outcome for c in checks[:2]] == [Outcome.PASS, Outcome.PASS]
    switched = [c for c in ctx.stack.calls if c[0] == "exec"]
    assert "default_transaction_read_only = on" in switched[0][-1]
    assert "RESET default_transaction_read_only" in switched[1][-1]


def test_db_readonly_is_partial_when_the_app_answers_500(ctx):
    ctx.prober.status_for = lambda method, path, options: 500 if method == "POST" else 200

    refused = db_readonly.run(ctx, EXPERIMENT["db-readonly"])[0]

    assert refused.outcome is Outcome.PARTIAL


def test_db_readonly_is_not_tested_when_writes_still_succeed(ctx):
    refused = db_readonly.run(ctx, EXPERIMENT["db-readonly"])[0]

    assert refused.outcome is Outcome.NOT_TESTED
    assert "didn't reach the app" in refused.measurement


def test_db_readonly_is_not_tested_for_other_databases(ctx):
    plan = PLAN.model_copy(deep=True)
    plan.dependencies[1].kind = "mysql"
    ctx.plan = plan

    checks = db_readonly.run(ctx, EXPERIMENT["db-readonly"])

    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)


# --- api-faults -------------------------------------------------------------------------------


def test_api_faults_writes_each_mode_for_the_stub_and_clears_it(ctx):
    seen = []
    mode_file = ctx.workspace / "chaos-stub-modes" / "weather" / "mode"
    mode_file.parent.mkdir(parents=True)
    cleared = []

    def observe(paths, seconds, at_end):
        seen.append(mode_file.read_text())
        at_end()
        cleared.append(mode_file.read_text())
        return [ProbeResult("/notes", 502, 0.05)]

    ctx.prober.observe = observe

    checks = api_faults.run(ctx, EXPERIMENT["api-faults"])

    assert seen == ["error", "huge"]
    assert cleared == ["", ""]  # by observe's at_end, when the window closes
    assert [(c.name, c.outcome) for c in checks] == [
        ("handles upstream error", Outcome.PASS),
        ("handles upstream huge", Outcome.PASS),
    ]


def test_graceful_rule_grades_500s_and_hangs():
    fine = [ProbeResult("/a", 503, 0.1), ProbeResult("/a", 200, 0.2)]
    unhandled = [ProbeResult("/a", 500, 0.1)]
    hung = [ProbeResult("/a", None, 20.0, error="ReadTimeout")]

    assert [graceful(r)[0] for r in (fine, unhandled, hung)] == [
        Outcome.PASS,
        Outcome.PARTIAL,
        Outcome.FAIL,
    ]


# --- graceful-shutdown ------------------------------------------------------------------------


def slow_prober(stack: Stack) -> FakeProber:
    """Requests take 0.2 s; those still running when the stop ends get no answer."""
    prober = FakeProber()

    def get(path):
        time.sleep(0.2)
        dropped = stack.drop and any(c[0] == "stop" for c in stack.calls)
        return ProbeResult(path, None if dropped else 200, 0.2, error="RemoteProtocolError")

    prober.get = get
    return prober


def test_graceful_shutdown_passes_when_in_flight_requests_finish(ctx, monkeypatch):
    monkeypatch.setattr(graceful_shutdown, "WARMUP", 0.3)
    ctx.stack.drop = False
    ctx.prober = slow_prober(ctx.stack)

    drained, exited = graceful_shutdown.run(ctx, EXPERIMENT["graceful-shutdown"])

    assert drained.outcome is Outcome.PASS and "in flight" in drained.measurement
    assert exited.outcome is Outcome.PASS
    assert ("start", "web") in ctx.stack.calls


def test_graceful_shutdown_fails_when_requests_drop_and_sigterm_is_ignored(ctx, monkeypatch):
    monkeypatch.setattr(graceful_shutdown, "WARMUP", 0.3)
    ctx.stack.drop = True
    ctx.stack.exit_code = 137
    ctx.prober = slow_prober(ctx.stack)

    drained, exited = graceful_shutdown.run(ctx, EXPERIMENT["graceful-shutdown"])

    assert drained.outcome is Outcome.FAIL
    assert exited.outcome is Outcome.FAIL and "SIGTERM was ignored" in exited.measurement


# --- security ---------------------------------------------------------------------------------


def test_secret_files_finds_env_files_and_keys_but_not_examples_or_system_files():
    names = [
        "app/backend/.env",
        "app/.env.example",
        "app/config/prod.env",
        "root/.ssh/id_rsa",
        "app/certs/server.key",
        "etc/ssl/private/ssl-cert-snakeoil.key",
        "usr/lib/python3/dist-packages/certifi/cacert.pem",
        "app/.venv/lib/python3.12/site-packages/x/test.pem",
        "app/main.py",
        "home/app/.aws/credentials",
    ]

    assert security.secret_files(names) == [
        "/app/backend/.env",
        "/app/config/prod.env",
        "/root/.ssh/id_rsa",
        "/app/certs/server.key",
        "/home/app/.aws/credentials",
    ]


def test_security_scan_fails_on_secrets_and_lists_names_only(ctx):
    ctx.stack.files = ["app/backend/.env", "app/main.py"]

    check = security.secrets_check(ctx, "security")

    assert (check.category, check.outcome, check.evidence) == (
        "secrets",
        Outcome.FAIL,
        ["/app/backend/.env"],
    )


def test_injection_finds_executed_payloads_database_errors_and_stack_traces(ctx):
    def request(method, path, body=None, **options):
        text = options.get("content", "") + path
        if "etc%2Fpasswd" in path:
            return ProbeResult(path, 200, 0.01, body="root:x:0:0:root:/root:/bin/sh")
        if "sql" in text or "%27" in path:
            return ProbeResult(
                path, 500, 0.01, body='psycopg2.errors.SyntaxError: syntax error at or near "OR"'
            )
        if "1337" in text:
            return ProbeResult(path, 500, 0.01, body="Traceback (most recent call last):\n  File x")
        return ProbeResult(path, 400, 0.01)

    ctx.prober.request = request

    injection, leaks = security.injection_checks(ctx, "security", None)

    assert injection.outcome is Outcome.FAIL
    assert any("a file outside the app was read" in line for line in injection.evidence)
    assert any("a database error came back" in line for line in injection.evidence)
    assert leaks.outcome is Outcome.FAIL


def test_injection_passes_when_payloads_get_plain_4xx(ctx):
    ctx.prober.status_for = lambda method, path, options: 422

    injection, leaks = security.injection_checks(ctx, "security", None)

    assert (injection.outcome, leaks.outcome) == (Outcome.PASS, Outcome.PASS)


def test_protected_routes_that_answer_anonymously_fail(ctx):
    ctx.prober.request = lambda method, path, anonymous=False: ProbeResult(path, 200, 0.01)

    check = security.protected_check(ctx, "security", ["/admin"])

    assert check.outcome is Outcome.FAIL


def test_protected_routes_that_refuse_pass(ctx):
    ctx.prober.request = lambda method, path, anonymous=False: ProbeResult(path, 401, 0.01)

    assert security.protected_check(ctx, "security", ["/admin"]).outcome is Outcome.PASS


def test_cors_that_echoes_any_origin_with_credentials_fails(ctx):
    headers = {
        "access-control-allow-origin": security.EVIL,
        "access-control-allow-credentials": "true",
    }
    ctx.prober.request = lambda method, path, body=None, **o: ProbeResult(
        path, 200, 0.01, headers=headers
    )

    assert security.cors_check(ctx, "security").outcome is Outcome.FAIL


def test_cors_wildcard_without_credentials_passes(ctx):
    headers = {"access-control-allow-origin": "*"}
    ctx.prober.request = lambda method, path, body=None, **o: ProbeResult(
        path, 200, 0.01, headers=headers
    )

    assert security.cors_check(ctx, "security").outcome is Outcome.PASS


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (413, None, Outcome.PASS),
        (None, "RemoteProtocolError", Outcome.PASS),
        (201, None, Outcome.PARTIAL),
        (500, None, Outcome.FAIL),
    ],
)
def test_oversized_bodies(ctx, status, error, expected):
    def request(method, path, body=None, **options):
        if "content" in options:  # the 50 MB body; the baseline request is a small valid one
            return ProbeResult(path, status, 0.5, error=error)
        return ProbeResult(path, 201, 0.01)

    ctx.prober.request = request

    assert security.body_check(ctx, "security", None).outcome is expected


def test_oversized_body_skips_a_route_that_fails_on_a_valid_request(ctx):
    ctx.prober.request = lambda method, path, body=None, **o: ProbeResult(path, 502, 0.01)

    check = security.body_check(ctx, "security", None)

    assert check.outcome is Outcome.NOT_TESTED


def test_rate_limits_pass_only_with_a_429(ctx):
    statuses = iter([200] * 50 + [429] * 50)
    ctx.prober.request = lambda method, path, body=None, **o: ProbeResult(
        path, next(statuses), 0.01
    )

    assert security.rate_check(ctx, "security", ["POST /login"]).outcome is Outcome.PASS
    ctx.prober.request = lambda method, path, body=None, **o: ProbeResult(path, 200, 0.01)
    assert security.rate_check(ctx, "security", ["/search"]).outcome is Outcome.FAIL


def test_rate_limit_bursts_send_a_valid_body_and_skip_routes_that_refuse_it(ctx):
    from chaos_score.plan import ReadProbe

    sent = []

    def request(method, path, body=None, form=None, **o):
        sent.append(form)
        return ProbeResult(path, 422, 0.01)

    ctx.prober.request = request
    login = ReadProbe(path="/login", form={"user": "a"})

    check = security.rate_check(ctx, "security", [login])

    assert sent[0] == {"user": "a"}
    assert check.outcome is Outcome.NOT_TESTED and "refused as invalid" in check.evidence[0]


def test_zap_alerts_keep_medium_and_high():
    report = {
        "site": [
            {
                "alerts": [
                    {"riskcode": "3", "riskdesc": "High (Medium)", "name": "SQL Injection",
                     "instances": [{"uri": "http://toxiproxy:18000/notes"}]},
                    {"riskcode": "1", "name": "Server Leaks Version"},
                ]
            }
        ]
    }  # fmt: skip

    assert security.zap_alerts(report) == [
        "High (Medium): SQL Injection http://toxiproxy:18000/notes"
    ]


def test_zap_needs_an_openapi_document():
    plan = {"repo": "r", "app": "web", "port": 1, "experiments": [{"security": {"zap": True}}]}
    with pytest.raises(Exception, match="zap needs 'openapi'"):
        parse_plan(plan)


def test_security_run_returns_every_check_in_the_security_categories(ctx):
    checks = security.run(ctx, EXPERIMENT["security"])

    assert {c.name for c in checks} == set(security.CHECKS) - {security.ZAP_CHECK}
    assert {c.category for c in checks} <= set(SECURITY)


# --- the separate score -----------------------------------------------------------------------


def test_security_checks_get_their_own_score_and_leave_resilience_alone(tmp_path):
    checks = [
        Check("crash-restart", "recovery time", "recovery", Outcome.PASS, "1 s"),
        Check("security", security.SECRETS, "secrets", Outcome.FAIL, "1 file"),
        Check("security", security.INJECTION, "injection", Outcome.PASS, "0"),
    ]

    assert score(checks).score == 100
    assert score(checks, SECURITY).score == 55  # 30 of 55 testable points
    assert points_at_stake(checks, {"security"}) == 45.5

    result = build_result(
        repo="notes", run_dir=tmp_path, started=_now(), finished=_now(), planned=2, checks=checks
    )
    assert result["score"] == 100 and result["security"]["score"] == 55
    assert "Security 55/100  (coverage 55%)" in summary(result, tmp_path / "r.md")


def _now():
    from datetime import datetime

    return datetime(2026, 12, 14, 12, 0, 0)


def test_dep_restart_without_a_compose_service_is_not_tested(ctx):
    plan = PLAN.model_copy(deep=True)
    plan.experiments[3].params.dependency = "weather"
    ctx.plan = plan

    checks = dep_restart.run(ctx, plan.experiments[3])

    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)


def test_stub_modes_run_in_the_real_stub_script(tmp_path):
    """The stub answers each fault mode, and its normal answer once the mode is cleared."""
    import json
    import socket
    import urllib.error
    import urllib.request

    from chaos_score.sandbox import STUB_SCRIPT

    (tmp_path / "stub.py").write_text(STUB_SCRIPT)
    mode = tmp_path / "mode"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"STUB_PORT": str(port), "STUB_MODE": str(mode), "STUB_RESPONSES": str(tmp_path / "x")}
    process = subprocess.Popen(["python3", str(tmp_path / "stub.py")], env=env)
    try:
        url = f"http://127.0.0.1:{port}/v1"
        for _ in range(50):
            try:
                urllib.request.urlopen(url, timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        mode.write_text("rate-limit")
        with pytest.raises(urllib.error.HTTPError) as limited:
            urllib.request.urlopen(url, timeout=2)
        assert (limited.value.code, limited.value.headers["Retry-After"]) == (429, "30")
        mode.write_text("malformed")
        assert urllib.request.urlopen(url, timeout=2).read() == b'{"truncated": '
        mode.write_text("")
        assert json.loads(urllib.request.urlopen(url, timeout=2).read()) == {}
    finally:
        process.kill()
        process.wait()


def test_db_readonly_is_not_tested_when_redis_refuses_the_switch(ctx):
    plan = PLAN.model_copy(deep=True)
    plan.experiments[4].params.dependency = "redis"
    ctx.plan = plan
    ctx.stack.exec = lambda service, *command: subprocess.CompletedProcess(
        command, 0, "NOAUTH Authentication required.\n", ""
    )

    checks = db_readonly.run(ctx, plan.experiments[4])

    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)
    assert "NOAUTH" in checks[0].measurement
