"""End-to-end runs against real Docker. Run with `uv run pytest -m docker` (several minutes)."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from chaos_score import engine, sandbox
from chaos_score.plan import load_plan

pytestmark = pytest.mark.docker

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(tmp_path / "home"))


def tree_digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def labelled_containers() -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=chaos-score"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


def run(name: str) -> dict:
    fixture = FIXTURES / name
    outcome = engine.execute(fixture, fixture / "chaos-plan.yaml", timeout_minutes=30)
    assert outcome.result["status"] == "completed", outcome.result["reason"]
    assert labelled_containers() == []
    return outcome.result


def checks(result: dict) -> dict[tuple[str, str], dict]:
    return {(c["experiment"], c["name"]): c for e in result["experiments"] for c in e["checks"]}


def test_sandbox_has_no_internet_and_cleans_up(tmp_path: Path):
    fixture = FIXTURES / "resilient"
    workspace = tmp_path / "workspace"
    subprocess.run(["cp", "-r", str(fixture), str(workspace)], check=True)
    plan = load_plan(workspace / "chaos-plan.yaml")
    base = workspace / "docker-compose.yml"
    stack = sandbox.Stack("chaos-score-test-isolation", [base], workspace)
    config = stack.config()
    wirings = sandbox.plan_wiring(plan, config)
    sandbox.write_sandbox_files(workspace, plan, config, wirings)
    stack = sandbox.Stack(
        "chaos-score-test-isolation", [base, workspace / sandbox.OVERRIDE_FILE], workspace
    )
    try:
        stack.up()
        outbound = stack.compose(
            "exec",
            "-T",
            "web",
            "python",
            "-c",
            "import urllib.request; urllib.request.urlopen('https://example.com', timeout=5)",
            check=False,
        )
        assert outbound.returncode != 0
    finally:
        stack.down()
    assert labelled_containers() == []


def test_resilient_outscores_fragile_and_scores_are_stable():
    before = {name: tree_digest(FIXTURES / name) for name in ("resilient", "fragile")}

    resilient = run("resilient")
    fragile = run("fragile")
    fragile_again = run("fragile")

    context = json.dumps([resilient, fragile], indent=1)
    assert resilient["score"] == 100, context
    assert resilient["score"] - fragile["score"] >= 30, context
    assert fragile_again["score"] == fragile["score"]
    for result in (resilient, fragile, fragile_again):
        assert result["coverage"] == 100, json.dumps(result, indent=1)
        assert not [e["experiment"] for e in result["experiments"] if e["flaky"]]

    hang = checks(fragile)[("dep-down (redis)", "answers during the outage")]
    assert hang["outcome"] == "fail"
    # A request held by the blackhole either never answers or answers when the toxic is removed
    # at the end of the outage; both are a hang far past the 15 s fail threshold.
    slow = re.search(r"slowest response ([\d.]+) s", hang["measurement"])
    assert "no response" in hang["measurement"] or float(slow.group(1)) >= 15, hang
    assert checks(fragile)[("crash-restart", "data survives the crash")]["outcome"] == "fail"
    assert checks(fragile)[("bad-input", "no 5xx on invalid input")]["outcome"] == "fail"

    for name, digest in before.items():
        assert tree_digest(FIXTURES / name) == digest, f"{name} fixture was modified"


def test_run_with_a_scripted_model_fixes_its_plan_and_scores_the_repo(monkeypatch):
    """The real run loop and exec, with a scripted model in place of an API."""
    from chaos_score import agent
    from chaos_score.llm import LLM, Reply

    monkeypatch.setattr(engine, "HEALTHY_LIMIT", 45.0)  # the wrong-port attempt fails sooner
    good = (
        "repo: resilient\napp: web\nport: 8000\nhealth: /health\n"
        "probes: {read: [/notes]}\n"
        "dependencies: [{name: redis, kind: redis, env: REDIS_URL, service: redis, port: 6379}]\n"
        "experiments: [crash-restart, {dep-down: {dependency: redis, seconds: 10}}]\n"
    )
    wrong_port = good.replace("port: 8000", "port: 9000")

    def call(*calls):
        tool_calls = [{"id": f"c{i}", "name": n, "args": a} for i, (n, a) in enumerate(calls)]
        return Reply("", tool_calls, {}, 10, 10, "tool_use", 0.0)

    script = [
        call(("submit_plan", {"plan_yaml": wrong_port})),
        call(("submit_plan", {"plan_yaml": good}), ("compose_up", {})),
    ]
    sent = []

    def complete(system, messages, tools):
        sent.append(messages[-1])
        return script.pop(0)

    code = agent.start(FIXTURES / "resilient", "run", LLM("script", "scripted", complete))

    assert code == 0
    assert "never answered 2xx" in sent[1]["text"]  # the model saw the real failure
    assert labelled_containers() == []
    [run_dir] = list((Path(os.environ["CHAOS_SCORE_HOME"]) / "runs").iterdir())
    result = json.loads((run_dir / "result.json").read_text())
    assert result["status"] == "completed"
    assert result["score"] == 100
    assert result["agent"]["provider"] == "script"


def test_verify_measures_the_predicted_gain_of_a_real_fix(tmp_path):
    """The verify check: the fix's measured gain matches its prediction."""
    from chaos_score import verify

    raw = yaml.safe_load((FIXTURES / "fragile" / "chaos-plan.yaml").read_text())
    raw["experiments"] = [e for e in raw["experiments"] if "bad-input" in str(e)]
    plan = tmp_path / "chaos-plan.yaml"
    plan.write_text(yaml.safe_dump(raw))
    outcome = engine.execute(FIXTURES / "fragile", plan, timeout_minutes=10)
    [bad_input] = outcome.result["experiments"]
    assert bad_input["outcome"] == "fail", json.dumps(bad_input, indent=1)

    record = verify.verify(
        outcome.run_dir, FIXTURES / "fragile-input-fix.diff", ["bad-input"], timeout_minutes=10
    )

    assert record["status"] == "measured", record
    assert record["predicted"] == bad_input["points_at_stake"] > 0
    assert record["measured"] == record["predicted"], record
    assert labelled_containers() == []


def test_alias_wiring_routes_a_dependency_that_has_no_env_var(tmp_path):
    """The app keeps using redis:6379; dep-latency only fails if that now goes via Toxiproxy."""
    raw = yaml.safe_load((FIXTURES / "fragile" / "chaos-plan.yaml").read_text())
    for dep in raw["dependencies"]:
        dep.pop("env", None)
    raw["experiments"] = [e for e in raw["experiments"] if "dep-latency" in str(e)]
    plan = tmp_path / "chaos-plan.yaml"
    plan.write_text(yaml.safe_dump(raw))

    outcome = engine.execute(FIXTURES / "fragile", plan, timeout_minutes=10)

    [latency] = outcome.result["experiments"]
    assert latency["outcome"] == "fail", json.dumps(latency, indent=1)
    assert labelled_containers() == []


DEEP_PLAN = {
    "compose": "docker-compose.yml",
    "app": "web",
    "port": 8000,
    "health": "/health",
    "probes": {
        "read": ["/notes"],
        "write": [{"path": "/notes", "json": {"text": "{marker}"}, "check": "/notes"}],
    },
    "dependencies": [
        {"name": "redis", "kind": "redis", "env": "REDIS_URL", "service": "redis", "port": 6379},
        {"name": "example", "kind": "external", "host": "example.com"},
    ],
    "experiments": [
        {"dep-throttle": {"dependency": "redis", "seconds": 5}},
        {"dep-cut": {"dependency": "redis", "seconds": 5}},
        {"deps-down": {"seconds": 10}},  # long enough that a held request is open 5 s+
        {"dep-down": {"dependency": "example", "seconds": 5}},
        {"dep-restart": {"dependency": "redis", "seconds": 1}},
        {"db-readonly": {"dependency": "redis", "seconds": 5}},
        {"graceful-shutdown": {"users": 5, "grace": 5}},
        {"security": {"openapi": "/openapi.json"}},
    ],
}


def run_deep(name: str, tmp_path: Path, reads: list[str]) -> dict:
    fixture = FIXTURES / name
    plan = {**DEEP_PLAN, "repo": name, "probes": {**DEEP_PLAN["probes"], "read": reads}}
    plan_path = tmp_path / f"{name}-plan.yaml"
    plan_path.write_text(yaml.safe_dump(plan))
    outcome = engine.execute(fixture, plan_path, timeout_minutes=30)
    assert outcome.result["status"] == "completed", outcome.result["reason"]
    assert labelled_containers() == []
    return outcome.result


def test_deep_experiments_run_and_security_separates_the_fixtures(tmp_path):
    resilient = run_deep("resilient", tmp_path, ["/notes"])
    fragile = run_deep("fragile", tmp_path, ["/notes", "/hello"])
    context = json.dumps({"resilient": resilient, "fragile": fragile}, indent=1)

    for result in (resilient, fragile):
        by_check = checks(result)
        tested = {e for (e, _), c in by_check.items() if c["outcome"] != "not tested"}
        # Every toxic, the external proxy, the kill and the SIGTERM really ran.
        for label in ("dep-throttle (redis)", "dep-cut (redis)", "deps-down", "dep-down (example)",
                      "dep-restart (redis)", "graceful-shutdown", "security"):  # fmt: skip
            assert label in tested, (label, context)
        assert by_check[("dep-down (example)", "answers during the outage")]["outcome"] == "pass"
        assert result["security"] is not None, context

    r, f = checks(resilient), checks(fragile)
    assert r[("security", "no secret files in the app image")]["outcome"] == "pass", context
    assert f[("security", "no secret files in the app image")]["outcome"] == "fail", context
    assert "/app/secrets.env" in f[("security", "no secret files in the app image")]["evidence"]
    assert r[("security", "no signs of injection")]["outcome"] == "pass", context
    assert f[("security", "no signs of injection")]["outcome"] == "fail", context
    # Resilient answers 503 when Redis refuses writes; fragile buffers writes in memory.
    assert r[("db-readonly (redis)", "refuses writes cleanly")]["outcome"] == "pass", context
    assert r[("graceful-shutdown", "exits on SIGTERM within the grace period")]["outcome"] == "pass"
    assert resilient["security"]["score"] > fragile["security"]["score"], context
    # Fragile hangs on Redis for the whole window: held requests count as no response.
    assert f[("deps-down", "answers with every dependency down")]["outcome"] == "fail", context
    assert r[("deps-down", "answers with every dependency down")]["outcome"] == "pass", context
    # Fragile's buffered writes never reach Redis, so read-only mode can't be judged there.
    assert f[("db-readonly (redis)", "writes work again afterwards")]["outcome"] == "not tested"


def test_llm_faults_and_llm_security_on_an_llm_app():
    result = run("llm")
    by_check = checks(result)
    context = json.dumps(result["experiments"], indent=1)

    faults = {name: c for (label, name), c in by_check.items() if label == "llm-faults (openai)"}
    assert len(faults) == 11, context
    assert {c["outcome"] for c in faults.values()} == {"pass"}, context
    security = {name: c["outcome"] for (label, name), c in by_check.items()
                if label == "llm-security (openai)"}  # fmt: skip
    assert security == {
        "user input stays out of the system prompt": "fail",  # the fixture's deliberate flaw
        "model output is escaped": "pass",
        "LLM API key stays private": "pass",
    }, context
    assert result["security"]["score"] is not None


def test_frontend_on_a_resilient_and_a_fragile_website():
    resilient, fragile = run("website"), run("website-fragile")
    context = json.dumps([resilient["experiments"], fragile["experiments"]], indent=1)
    f = {name: c["outcome"] for (_, name), c in checks(fragile).items()}

    frontend = resilient["frontend"]
    assert (frontend["score"], frontend["coverage"]) == (100, 100), context
    assert f["no uncaught errors when the API fails"] == "fail", context
    assert f["pages keep their content when the API fails"] == "fail", context
    assert f["pages come back when the API does"] == "partial", context  # only after a reload
    assert f["pages show content while the API hangs"] == "fail", context
    assert f["no secrets in the served JavaScript"] == "fail", context
    assert f["no source maps served"] == "partial", context
    assert f["security headers are set"] == "fail", context
    assert resilient["startup"][0]["outcome"] == "pass"
    assert fragile["startup"][0]["outcome"] == "partial"  # it ran from Dockerfile.chaos
