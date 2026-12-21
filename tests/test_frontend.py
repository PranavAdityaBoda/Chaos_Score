"""The frontend experiment's grading, its sandbox service and score, and the no-Docker path:
Dockerfile.chaos and the static review. The browser itself runs in the Docker tests."""

from datetime import datetime
from pathlib import Path

from test_experiments import FakeProber, FakeStack

from chaos_score import cli, engine, report, sandbox, tools
from chaos_score.experiments import Context, frontend
from chaos_score.plan import parse_plan
from chaos_score.probes import ProbeResult
from chaos_score.review import static_review
from chaos_score.scoring import Outcome
from chaos_score.tools import ToolContext

PLAN = {
    "repo": "shop",
    "compose": "docker-compose.yml",
    "app": "web",
    "port": 80,
    "health": "/",
    "experiments": [{"frontend": {"pages": ["/"], "api": "/api/"}}],
}


def visit(mode: str, **fields) -> dict:
    return {"page": "/", "mode": mode, "status": 200, "visible": 0.4, "text": "Shop apple pear",
            "errors": [], **fields}  # fmt: skip


def outcomes(checks) -> dict[str, str]:
    return {c.name: c.outcome for c in checks}


def test_a_page_that_survives_its_api_failing_passes():
    visits = [visit("baseline"), visit("error", text="Shop: items unavailable", recovered=4.1)]

    assert set(outcomes(frontend.fault_checks("frontend", visits, "/api/")).values()) == {"pass"}


def test_a_page_that_crashes_goes_blank_and_needs_a_reload_fails():
    visits = [
        visit("baseline"),
        visit("error", text="", errors=["TypeError: data.map is not a function"],
              recovered=None, after_reload=True),
    ]  # fmt: skip

    checks = frontend.fault_checks("frontend", visits, "/api/")

    assert outcomes(checks) == {
        frontend.ERRORS: Outcome.FAIL,
        frontend.BLANK: Outcome.FAIL,
        frontend.RECOVERS: Outcome.PARTIAL,
    }
    assert "data.map is not a function" in checks[0].evidence[0]


def test_errors_the_page_has_anyway_dont_count_and_no_api_means_not_tested():
    noisy = visit("baseline", errors=["ResizeObserver loop"])
    visits = [noisy, visit("offline", errors=["ResizeObserver loop"], recovered=1.0)]

    assert outcomes(frontend.fault_checks("f", visits, "/api/"))[frontend.ERRORS] is Outcome.PASS
    assert {c.outcome for c in frontend.fault_checks("f", visits, None)} == {Outcome.NOT_TESTED}


def test_speed_grades_the_slowest_page_and_a_page_with_no_text_fails():
    fast, slow = visit("baseline"), visit("baseline", visible=6.0)

    assert frontend.speed_check("f", frontend.SPEED, [fast]).outcome is Outcome.PASS
    assert frontend.speed_check("f", frontend.SPEED, [fast, slow]).outcome is Outcome.PARTIAL
    blank = visit("hang", visible=None)
    assert frontend.speed_check("f", frontend.HANG, [blank]).outcome is Outcome.FAIL
    assert frontend.speed_check("f", frontend.HANG, []).outcome is Outcome.NOT_TESTED


def test_scripts_with_keys_fail_and_source_maps_are_partial():
    scripts = [{"url": "/app.js", "secrets": ["AWS access key"], "map": True}]

    checks = frontend.script_checks("f", scripts)

    assert outcomes(checks) == {frontend.SECRETS: Outcome.FAIL, frontend.MAPS: Outcome.PARTIAL}
    assert checks[0].evidence == ["/app.js: AWS access key"]


def run_with(tmp_path: Path, monkeypatch, found, headers: dict[str, str]):
    plan = parse_plan(PLAN)
    prober = FakeProber()
    prober.request = lambda method, path, **o: ProbeResult(path, 200, 0.01, headers=headers)
    ctx = Context(plan, FakeStack(tmp_path), None, prober, {}, lambda *a, **k: None, tmp_path)
    monkeypatch.setattr(frontend, "browse", lambda ctx, params: found)
    return frontend.run(ctx, plan.experiments[0])


def test_run_grades_the_browser_results_and_the_headers(tmp_path, monkeypatch):
    secure = {"Content-Security-Policy": "default-src 'self'", "X-Frame-Options": "DENY",
              "X-Content-Type-Options": "nosniff"}  # fmt: skip
    found = {
        "visits": [visit("baseline"), visit("hang", text="Loading", visible=0.3, recovered=3.0)],
        "scripts": [{"url": "/app.js", "secrets": [], "map": False}],
    }

    checks = run_with(tmp_path, monkeypatch, found, secure)

    assert {c.outcome for c in checks} == {Outcome.PASS}
    now = datetime.now()
    result = report.build_result(
        repo="shop", run_dir=tmp_path, started=now, finished=now, planned=1, checks=checks
    )
    assert result["frontend"]["score"] == 100 and result["security"] is None
    assert "Frontend 100/100" in report.summary(result, tmp_path / "r.md")


def test_a_browser_that_never_ran_leaves_only_the_header_check(tmp_path, monkeypatch):
    checks = run_with(tmp_path, monkeypatch, "the browser image did not build", {})

    tested = [c for c in checks if c.outcome is not Outcome.NOT_TESTED]
    assert [c.name for c in tested] == [frontend.HEADERS] and tested[0].outcome is Outcome.FAIL


def test_the_browser_service_is_added_only_for_a_frontend_plan():
    config = {"services": {"web": {"build": "."}}}
    plan = parse_plan(PLAN)

    override = sandbox.build_override(config, plan, [], Path("/w"))
    browser = override["services"][sandbox.BROWSER]

    assert browser["profiles"] == [sandbox.TOOLS_PROFILE]
    assert browser["image"] == sandbox.BROWSER_IMAGE
    assert "--only-shell chromium" in browser["build"]["dockerfile_inline"]
    without = parse_plan({**PLAN, "experiments": ["crash-restart"]})
    services = sandbox.build_override(config, without, [], Path("/w"))["services"]
    assert sandbox.BROWSER not in services


# --- repos with no Docker setup ---------------------------------------------------------------


def test_write_dockerfile_needs_a_from_line_and_writes_only_dockerfile_chaos(tmp_path):
    ctx = ToolContext(workspace=tmp_path, check_plan=lambda plan: [])
    allowed = tools.UNDERSTAND_TOOLS

    assert not tools.call(ctx, allowed, "write_dockerfile", {"content": "RUN echo hi"})[1]
    output, ok = tools.call(ctx, allowed, "write_dockerfile", {"content": "FROM python:3.12\n"})

    assert ok and "compose: Dockerfile.chaos" in output
    assert (tmp_path / sandbox.GENERATED_DOCKERFILE).read_text() == "FROM python:3.12\n"


def test_a_generated_dockerfile_caps_the_startup_check_at_partial():
    generated = parse_plan({**PLAN, "compose": sandbox.GENERATED_DOCKERFILE})

    assert engine.startup_check(generated).outcome is Outcome.PARTIAL
    assert engine.startup_check(parse_plan(PLAN)).outcome is Outcome.PASS


def test_static_review_finds_missing_timeouts_debug_mode_and_no_health_route(tmp_path):
    (tmp_path / "app.py").write_text(
        "import requests\n"
        "requests.get(URL)\n"
        "requests.post(URL,\n    json=body,\n    timeout=5)\n"
        "app.run(debug=True)\n"
    )
    (tmp_path / "main.go").write_text("resp, err := http.Get(url)\nc := &http.Client{}\n")

    findings = static_review(tmp_path)

    assert findings == [
        "app.py:2: HTTP call with no timeout: a slow server hangs this request",
        "app.py:6: debug mode on: errors show stack traces and the debugger",
        "main.go:1: uses Go's default HTTP client, which has no timeout",
        "main.go:2: http.Client with no Timeout",
        "no health route found (looked for /health, /healthz, /ready, /readyz, /livez, /ping)",
    ]


def test_the_review_command_and_a_could_not_run_report_show_the_findings(tmp_path, capsys):
    (tmp_path / "app.py").write_text('@app.get("/health")\nrequests.get(URL)\n')

    assert cli.main(["review", str(tmp_path)]) == 0
    assert "app.py:2: HTTP call with no timeout" in capsys.readouterr().out
    now = datetime.now()
    result = report.build_result(
        repo="r", run_dir=tmp_path, started=now, finished=now, planned=1, checks=[],
        status=report.COULD_NOT_RUN, reason="build failed", static_review=static_review(tmp_path),
    )  # fmt: skip
    assert "## Static review" in report.render_markdown(result, [])
    assert "Static review: 1 finding in the report" in report.summary(result, tmp_path / "r.md")
