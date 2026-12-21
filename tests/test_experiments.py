"""Decision logic of the milestone 3 experiments, with fakes standing in for Docker and the app."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from chaos_score.experiments import (
    Context,
    bad_input,
    cpu_throttle,
    dep_reset,
    disk_full,
    load_spike,
    mem_pressure,
    missing_config,
)
from chaos_score.plan import parse_plan
from chaos_score.probes import ProbeResult
from chaos_score.sandbox import Wiring
from chaos_score.scoring import Outcome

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
            {"name": "redis", "kind": "redis", "env": "REDIS_URL", "service": "redis", "port": 6379}
        ],
        "experiments": [
            {"dep-reset": {"dependency": "redis", "seconds": 1}},
            {"cpu-throttle": {"seconds": 1}},
            {"mem-pressure": {"seconds": 1}},
            {"disk-full": {"service": "redis", "path": "/data", "seconds": 1}},
            "bad-input",
            {"load-spike": {"users": 2, "seconds": 1}},
            {"missing-config": {"env": ["REDIS_URL", "UNSET"]}},
        ],
    }
)
EXPERIMENT = {e.name: e for e in PLAN.experiments}


def ok(path: str = "/health", body: str = "") -> ProbeResult:
    return ProbeResult(path, 200, 0.01, body=body)


class FakeStack:
    def __init__(self, tmp_path: Path):
        self.cwd = tmp_path
        self.calls: list[tuple] = []
        self.state = {
            "Status": "running",
            "OOMKilled": False,
            "StartedAt": "t0",
            "Restarting": False,
        }
        self.restart_count = 0
        self.exec_returncode = 0
        self.logs_text = ""
        self.inspections = 0
        self.exit_after_inspections: int | None = None

    def started_at(self, service):
        return self.state["StartedAt"]

    def inspect(self, service):
        self.inspections += 1
        if (
            self.exit_after_inspections is not None
            and self.inspections > self.exit_after_inspections
        ):
            self.state["Status"] = "exited"
        return {"State": dict(self.state), "RestartCount": self.restart_count}

    def update(self, service, *args):
        self.calls.append(("update", *args))

    def recreate(self, service, extra=None):
        self.calls.append(("recreate", service, [p.name for p in extra or []]))

    def memory_usage(self, service):
        return 100 * 1024 * 1024

    def exec(self, service, *command):
        self.calls.append(("exec", *command))
        return subprocess.CompletedProcess(command, self.exec_returncode, "", "sh: not found")

    def logs(self, *services, tail=50):
        return self.logs_text

    def config(self):
        return {"services": {"web": {"environment": {"REDIS_URL": "redis://toxiproxy:20000/0"}}}}


class FakeProber:
    timeout = 20.0

    def __init__(self):
        self.store: list[str] = []  # bodies POSTed, readable from GET /notes
        self.capacity = 1000  # POSTs stored before writes start going missing
        self.recovers = True
        self.requests: list[tuple] = []
        self.status_for = lambda method, path, options: 200

    def request(self, method, path, body=None, **options):
        self.requests.append((method, path, body, options))
        if method == "POST" and body is not None and len(self.store) < self.capacity:
            self.store.append(str(body))
        status = self.status_for(method, path, options)
        return ProbeResult(path, status, 0.01, method=method)

    def get(self, path):
        return ok(path, body=" ".join(self.store))

    def observe(self, paths, seconds, at_end=lambda: None):
        at_end()
        return [ok(p) for p in paths]

    def wait_ok(self, paths, limit):
        return (1.0, [ok(p) for p in paths]) if self.recovers else (None, [])

    def load(self, paths, users, seconds):
        return 1000, [ProbeResult("/notes", 500, 0.1)] * 3


class FakeToxiproxy:
    def __init__(self):
        self.toxics: list[str] = []

    def add_toxic(self, proxy, name, kind, attributes):
        self.toxics.append(kind)

    def remove_toxic(self, proxy, name):
        pass


@pytest.fixture
def ctx(tmp_path: Path) -> Context:
    wiring = Wiring("redis", 20000, "redis:6379", "REDIS_URL", "redis://toxiproxy:20000/0")
    return Context(
        plan=PLAN,
        stack=FakeStack(tmp_path),
        toxiproxy=FakeToxiproxy(),
        prober=FakeProber(),
        wirings={"redis": wiring},
        trace=lambda event, **details: None,
    )


# --- dep-reset --------------------------------------------------------------------------------


def test_dep_reset_passes_when_reads_recover_without_a_restart(ctx):
    [check] = dep_reset.run(ctx, EXPERIMENT["dep-reset"])

    assert ctx.toxiproxy.toxics == ["reset_peer"]
    assert (check.category, check.outcome) == ("recovery", Outcome.PASS)


def test_dep_reset_is_not_tested_when_the_dependency_is_not_wired(ctx):
    ctx.wirings["redis"].reason = "env var REDIS_URL is not set"

    [check] = dep_reset.run(ctx, EXPERIMENT["dep-reset"])

    assert check.outcome is Outcome.NOT_TESTED
    assert ctx.toxiproxy.toxics == []


# --- cpu-throttle -----------------------------------------------------------------------------


def test_cpu_throttle_limits_cpus_then_recreates_the_app(ctx):
    [check] = cpu_throttle.run(ctx, EXPERIMENT["cpu-throttle"])

    assert ctx.stack.calls == [("update", "--cpus", "0.25"), ("recreate", "web", [])]
    assert (check.category, check.outcome) == ("load", Outcome.PASS)


# --- mem-pressure -----------------------------------------------------------------------------


def test_mem_pressure_passes_when_the_app_stays_up(ctx):
    [check] = mem_pressure.run(ctx, EXPERIMENT["mem-pressure"])

    limit = str(164 * 1024 * 1024)  # 1.2x of 100 MiB is 120; the 64 MiB headroom floor wins
    assert ctx.stack.calls[0] == ("update", "--memory", limit, "--memory-swap", limit)
    assert ctx.stack.calls[-1] == ("recreate", "web", [])
    assert check.outcome is Outcome.PASS


def test_mem_pressure_oom_kill_that_recovers_is_partial(ctx):
    ctx.stack.state["OOMKilled"] = True

    [check] = mem_pressure.run(ctx, EXPERIMENT["mem-pressure"])

    assert check.outcome is Outcome.PARTIAL


def test_mem_pressure_restart_that_never_recovers_fails(ctx):
    ctx.stack.state["Status"] = "restarting"
    ctx.prober.recovers = False

    [check] = mem_pressure.run(ctx, EXPERIMENT["mem-pressure"])

    assert check.outcome is Outcome.FAIL


# --- disk-full --------------------------------------------------------------------------------


def test_disk_full_fills_then_frees_and_passes_when_data_survives(ctx):
    checks = disk_full.run(ctx, EXPERIMENT["disk-full"])

    assert [c.outcome for c in checks] == [Outcome.PASS] * 3
    assert {c.category for c in checks} == {"data"}
    fill, *rest = [c for c in ctx.stack.calls if c[0] == "exec"]
    assert "of=/data/.chaos-fill" in fill[-1]
    assert ("exec", "rm", "-f", "/data/.chaos-fill") in rest


def test_disk_full_fails_the_data_check_when_writes_go_missing(ctx):
    ctx.prober.capacity = 0

    checks = disk_full.run(ctx, EXPERIMENT["disk-full"])

    assert checks[2].outcome is Outcome.FAIL


def test_disk_full_fails_the_data_check_when_only_the_write_after_recovery_is_lost(ctx):
    ctx.prober.capacity = 2  # the write before the fill and the one during it

    checks = disk_full.run(ctx, EXPERIMENT["disk-full"])

    assert checks[2].outcome is Outcome.FAIL
    assert "1 of 2 writes missing" in checks[2].measurement


def test_disk_full_is_not_tested_when_the_disk_cannot_be_filled(ctx):
    ctx.stack.exec_returncode = 127

    checks = disk_full.run(ctx, EXPERIMENT["disk-full"])

    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)
    assert "sh: not found" in checks[0].measurement
    assert ctx.stack.calls[-1] == ("exec", "rm", "-f", "/data/.chaos-fill")


# --- bad-input --------------------------------------------------------------------------------


def test_bad_input_cases_cover_write_fields_and_read_queries():
    labels = {(label, method, path) for label, method, path, _ in bad_input.cases(PLAN, None)}

    assert ("no body", "POST", "/notes") in labels
    assert ("body [1]", "POST", "/notes") in labels
    assert ("text=null", "POST", "/notes") in labels
    assert ("query ?page=-1&limit=abc", "GET", "/health?page=-1&limit=abc") in labels


def test_bad_input_reads_routes_from_openapi_and_skips_path_parameters():
    spec = {
        "paths": {
            "/items": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Item"}}
                        }
                    }
                }
            },
            "/items/{id}": {"get": {}},
            "/search": {"get": {}},
            "/broken": {"post": "not an operation"},
        },
        "components": {"schemas": {"Item": {"properties": {"name": {}}}}},
    }

    paths = {(method, path) for _, method, path, _ in bad_input.cases(PLAN, spec)}

    assert ("POST", "/items") in paths
    assert ("GET", "/search?q=%00%ff") in paths
    assert not any("{id}" in path for _, path in paths)


def test_bad_input_fails_when_any_case_gets_a_5xx(ctx):
    ctx.prober.status_for = lambda method, path, options: (
        500 if options.get("content") == "[1]" else 400
    )

    [check] = bad_input.run(ctx, EXPERIMENT["bad-input"])

    assert check.outcome is Outcome.FAIL  # 1 of 19 cases is over the 5% partial limit
    assert check.evidence == ["POST /notes: 500 in 0.01 s with body [1]"]


def test_bad_input_passes_when_every_case_is_a_4xx(ctx):
    ctx.prober.status_for = lambda method, path, options: 400

    [check] = bad_input.run(ctx, EXPERIMENT["bad-input"])

    assert (check.category, check.outcome) == ("input", Outcome.PASS)


# --- load-spike -------------------------------------------------------------------------------


def test_load_spike_grades_the_error_rate_and_the_app_afterwards(ctx):
    errors, after = load_spike.run(ctx, EXPERIMENT["load-spike"])

    assert errors.outcome is Outcome.PASS  # 3 of 1000 is 0.3%
    assert "3 of 1000 requests failed (0.3%)" in errors.measurement
    assert after.outcome is Outcome.PASS


# --- missing-config ---------------------------------------------------------------------------


def test_missing_config_passes_when_the_app_exits_at_once_naming_the_variable(ctx):
    ctx.stack.state["Status"] = "exited"
    ctx.stack.logs_text = "Traceback ...\nKeyError: 'REDIS_URL'\n"

    [check] = missing_config.run(ctx, EXPERIMENT["missing-config"])

    assert check.outcome is Outcome.PASS
    assert "UNSET is not set" in check.measurement
    written = (ctx.stack.cwd / missing_config.MISSING_FILE).read_text()
    assert "environment: !override {}" in written
    assert ctx.stack.calls == [
        ("recreate", "web", [missing_config.MISSING_FILE]),
        ("recreate", "web", []),
    ]


def test_missing_config_exit_without_naming_the_variable_is_partial(ctx):
    ctx.stack.restart_count = 1
    ctx.stack.logs_text = "worker failed to boot\n"

    [check] = missing_config.run(ctx, EXPERIMENT["missing-config"])

    assert check.outcome is Outcome.PARTIAL


def test_missing_config_fails_when_the_app_starts_and_then_fails_requests(ctx, monkeypatch):
    monkeypatch.setattr(missing_config, "FAIL_FAST", (0.0, 0.0))
    monkeypatch.setattr(ctx.prober, "get", lambda path: ProbeResult(path, 500, 0.01))

    [check] = missing_config.run(ctx, EXPERIMENT["missing-config"])

    assert check.outcome is Outcome.FAIL
    assert "started, then failed requests" in check.measurement


def test_missing_config_passes_when_the_app_works_without_the_variable(ctx, monkeypatch):
    monkeypatch.setattr(missing_config, "FAIL_FAST", (0.0, 0.0))

    [check] = missing_config.run(ctx, EXPERIMENT["missing-config"])

    assert check.outcome is Outcome.PASS
    assert "not required" in check.measurement


def test_disk_full_quotes_the_path_in_the_shell_command(ctx):
    experiment = parse_plan(
        {
            **PLAN.model_dump(by_alias=True, exclude={"experiments"}),
            "experiments": [{"disk-full": {"service": "redis", "path": "/data; reboot"}}],
        }
    ).experiments[0]

    disk_full.run(ctx, experiment)

    fill = next(c for c in ctx.stack.calls if c[0] == "exec")
    assert "of='/data; reboot/.chaos-fill'" in fill[-1]


def test_schemathesis_junit_report_gives_operations_and_failures():
    from chaos_score.experiments.bad_input import parse_junit, schemathesis_command

    text = (Path(__file__).parent / "fixtures" / "schemathesis-junit.xml").read_text()

    assert parse_junit(text) == (3, ["POST /notes"])
    command = schemathesis_command("/openapi.json")
    assert command[:6] == ["--profile", "chaos-tools", "run", "--rm", "chaos-schemathesis", "run"]
    assert "http://toxiproxy:18000/openapi.json" in command
    assert command[command.index("--seed") + 1] == "1"
    assert command[command.index("--exclude-method") + 1] == "DELETE"
    with_key = schemathesis_command("/openapi.json", headers={"X-API-Key": "k"})
    assert with_key[with_key.index("-H") + 1] == "X-API-Key: k"


def test_a_schemathesis_timeout_leaves_only_its_own_check_not_tested(tmp_path):
    from chaos_score.experiments import bad_input
    from chaos_score.sandbox import ComposeError

    class TimingOut:
        cwd = tmp_path

        def compose(self, *args, **kwargs):
            raise ComposeError("docker compose run timed out after 300 s")

    plan = SimpleNamespace(probes=SimpleNamespace(headers={}))
    ctx = SimpleNamespace(stack=TimingOut(), trace=lambda *a, **k: None, plan=plan)
    experiment = SimpleNamespace(label="bad-input", params=SimpleNamespace(openapi="/openapi.json"))

    check = bad_input.schemathesis_check(ctx, experiment)

    assert check.outcome == "not tested"
    assert "timed out" in check.evidence[0]


def test_bad_input_skips_a_route_that_fails_on_a_valid_request(ctx):
    def status(method, path, options):
        if path.startswith("/health"):
            return 502  # the route needs an upstream the sandbox can't reach
        return 400 if options else 201

    ctx.prober.status_for = status

    [check] = bad_input.run(ctx, EXPERIMENT["bad-input"])

    assert check.outcome is Outcome.PASS
    assert (
        "GET /health: 502 in 0.01 s on a valid request, so its cases were skipped" in check.evidence
    )
    assert not any(path.startswith("/health?") for _, path, _, _ in ctx.prober.requests)


def test_schemathesis_leaves_out_paths_that_fail_on_a_valid_request():
    command = bad_input.schemathesis_command("/openapi.json", {("GET", "/apod"), ("POST", "/apod")})

    assert command[-2:] == ["--exclude-path", "/apod"]
    assert command.count("--exclude-path") == 1


def test_write_probes_use_their_method(ctx):
    plan = PLAN.model_copy(deep=True)
    plan.probes.write[0].method = "PUT"
    ctx.plan = plan

    bad_input.run(ctx, EXPERIMENT["bad-input"])

    assert ("PUT", "/notes") in {(m, p) for m, p, _, _ in ctx.prober.requests}


def test_bad_input_sends_form_routes_bad_form_fields():
    form_plan = parse_plan(
        {"repo": "vote", "compose": "docker-compose.yml", "app": "vote", "port": 80, "health": "/",
         "probes": {"read": [{"path": "/", "form": {"vote": "a"}}]}, "experiments": ["bad-input"]}
    )  # fmt: skip

    planned = {label: options for label, _, _, options in bad_input.cases(form_plan, None)}

    assert planned["no form fields"] == {"form": {}}
    assert planned["vote=null"] == {"form": {"vote": "null"}}
    assert "no body" not in planned  # the JSON cases don't apply to a form
